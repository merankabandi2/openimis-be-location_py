from django.core.management.base import BaseCommand, CommandError

from core.models import InteractiveUser, Role, RoleRight, UserRole
from location.apps import LocationConfig
from location.models import UserDistrict

EXIT_FLAGGED = 1
EXIT_FAILED = 2


class Command(BaseCommand):
    help = (
        "Read-only report on the all-locations right: the roles holding it and their "
        "active users. Flags an active holder that also has valid district grants, a "
        "holding role that is deleted or blocked while it has active users and, when "
        "all_locations_expected_roles (role UUIDs) is configured, a holding role whose "
        "UUID is not in that list. "
        f"Exit code: 0 nothing flagged, {EXIT_FLAGGED} something flagged, "
        f"{EXIT_FAILED} the audit failed."
    )

    def handle(self, *args, **options):
        try:
            findings = self.audit()
        except Exception as exc:
            raise CommandError(f"The audit failed: {exc!r}", returncode=EXIT_FAILED) from exc
        for finding in findings:
            self.stdout.write(f"FLAG {finding}")
        if findings:
            raise CommandError(
                f"{len(findings)} finding(s) on the all-locations right.", returncode=EXIT_FLAGGED
            )
        self.stdout.write("No finding.")

    def audit(self):
        right_ids = sorted({int(right) for right in LocationConfig.gql_access_all_locations_perms or ()})
        role_ids = RoleRight.objects.filter(
            right_id__in=right_ids, *RoleRight.filter_validity()
        ).values("role_id")
        roles = list(Role.objects.filter(id__in=role_ids).order_by("name", "id"))
        # Active users with a valid assignment to a role, whatever the role's own state.
        active_users = InteractiveUser.objects.filter(*InteractiveUser.filter_validity())
        assigned = UserRole.filter_validity(prefix="user_roles__")

        self.stdout.write(
            f"All-locations right {', '.join(map(str, right_ids)) or '(none declared)'}: "
            f"{len(roles)} role(s) hold it."
        )
        findings = []
        for role in roles:
            states = []
            if role.validity_to is not None:
                states.append("deleted")
            if role.is_blocked:
                states.append("blocked")
            count = active_users.filter(user_roles__role=role, *assigned).distinct().count()
            self.stdout.write(
                f'  role "{role.name}" ({", ".join([f"id {role.id}", f"uuid {role.uuid}", *states])}): '
                f"{count} active user(s)"
            )
            if states and count:
                findings.append(
                    f'role "{role.name}" (id {role.id}) holds the right, is {" and ".join(states)} '
                    f"and has {count} active user(s)"
                )

        # A deleted role grants nothing (models.is_unrestricted_for_locations); a blocked one does.
        granting = [role for role in roles if role.validity_to is None]
        granted = UserDistrict.objects.filter(*UserDistrict.filter_validity())
        holders = (
            active_users.filter(user_roles__role__in=granting, *assigned)
            .filter(id__in=granted.values("user_id"))
            .distinct()
            .order_by("login_name", "id")
        )
        for user in holders:
            grants = granted.filter(user_id=user.id).count()
            findings.append(
                f'user "{user.login_name}" (id {user.id}) holds the right and has '
                f"{grants} valid district grant(s)"
            )

        # Roles are matched on their UUID: role names are not unique (a duplicated role
        # can carry the name of the role it copies).
        expected = LocationConfig.all_locations_expected_roles
        if expected is not None:
            expected_uuids = {str(entry).strip().lower() for entry in expected}
            for role in roles:
                if str(role.uuid).lower() not in expected_uuids:
                    findings.append(
                        f'role "{role.name}" (id {role.id}, uuid {role.uuid}) holds the right and '
                        "is not in all_locations_expected_roles"
                    )
        return findings
