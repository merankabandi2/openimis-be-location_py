from django.core.management.base import BaseCommand, CommandError

from core.models import InteractiveUser, Role, RoleRight, UserRole
from location.apps import LocationConfig
from location.models import UserDistrict


class Command(BaseCommand):
    help = (
        "Read-only report on the all-locations right: the roles holding it and their "
        "active users. Flags an active holder that also has valid district grants and, "
        "when all_locations_expected_roles is configured, a holding role not in that "
        "list. Exits non-zero when anything is flagged."
    )

    def handle(self, *args, **options):
        right_ids = sorted({int(right) for right in LocationConfig.gql_query_all_locations_perms or ()})
        role_ids = RoleRight.objects.filter(
            right_id__in=right_ids, *RoleRight.filter_validity()
        ).values("role_id")
        roles = list(Role.objects.filter(id__in=role_ids).order_by("name", "id"))
        # Active users with a valid assignment to one of `roles`: InteractiveUser.rights
        # reads valid RoleRight rows through valid UserRole rows, whatever the role's
        # own validity or blocked flag.
        active_users = InteractiveUser.objects.filter(*InteractiveUser.filter_validity())
        assigned = UserRole.filter_validity(prefix="user_roles__")

        self.stdout.write(
            f"All-locations right {', '.join(map(str, right_ids)) or '(none declared)'}: "
            f"{len(roles)} role(s) hold it."
        )
        for role in roles:
            states = [f"id {role.id}"]
            if role.validity_to is not None:
                states.append("deleted")
            if role.is_blocked:
                states.append("blocked")
            count = active_users.filter(user_roles__role=role, *assigned).distinct().count()
            self.stdout.write(f'  role "{role.name}" ({", ".join(states)}): {count} active user(s)')

        findings = []
        granted = UserDistrict.objects.filter(*UserDistrict.filter_validity())
        holders = (
            active_users.filter(user_roles__role__in=roles, *assigned)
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

        expected = LocationConfig.all_locations_expected_roles
        if expected is not None:
            for role in roles:
                if role.name not in expected:
                    findings.append(
                        f'role "{role.name}" (id {role.id}) holds the right and is not in '
                        "all_locations_expected_roles"
                    )

        for finding in findings:
            self.stdout.write(f"FLAG {finding}")
        if findings:
            raise CommandError(f"{len(findings)} finding(s) on the all-locations right.")
        self.stdout.write("No finding.")
