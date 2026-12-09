"""The all-locations right (121907): held through a role, it lifts the location
filter for its holder as a superuser's is lifted, and grants nothing else.

The rights are written as RoleRight rows with the raw identifier so that the
fixtures stand on their own, whatever the module declares.
"""
import datetime
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.core.cache import caches
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.db.models import Q
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

import core
from core.cache_control import get_cache_info, set_user_rights
from core.models import Role, RoleRight
from core.schema import update_or_create_role
from core.services.userServices import create_or_update_user_roles
from core.test_helpers import (
    create_test_interactive_user,
    create_test_officer,
    create_test_role,
    create_test_technical_user,
)
from core.utils import clear_access_cache
from location.apps import LocationConfig
from location.gql_mutations import (
    CreateLocationMutation,
    MoveLocationMutation,
    UpdateLocationMutation,
)
from location.models import (
    HealthFacility,
    Location,
    LocationManager,
    OfficerVillage,
    UserDistrict,
    is_unrestricted_for_locations,
)
from location.schema import Query
from location.services import LocationService
from location.test_helpers import assign_user_districts, create_test_health_facility, create_test_village

ALL_LOCATIONS = 121907
QUERY_LOCATIONS = 121901


def grant(role, right_id=ALL_LOCATIONS):
    return RoleRight.objects.create(
        role=role, right_id=right_id, audit_user_id=-1, validity_from=datetime.datetime.now()
    )


def async_mutations(enabled):
    return mock.patch.object(core, "async_mutations", enabled, create=True)


class AllLocationsFixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.v1 = create_test_village({"code": "ALLLOCV1"})
        cls.v2 = create_test_village({"code": "ALLLOCV2"})
        cls.d1, cls.d2 = cls.v1.parent.parent, cls.v2.parent.parent
        # one row located at each village
        create_test_officer(custom_props={"code": "ALLLOCO1"}, villages=[cls.v1])
        create_test_officer(custom_props={"code": "ALLLOCO2"}, villages=[cls.v2])

        cls.holder_role = create_test_role(["gql_query_locations_perms"], name="AllLocHolder")
        grant(cls.holder_role)
        cls.plain_role = create_test_role(["gql_query_locations_perms"], name="AllLocPlain")

        cls.holder = create_test_interactive_user(username="allloc_holder", roles=[cls.holder_role.id])
        cls.plain = create_test_interactive_user(username="allloc_plain", roles=[cls.plain_role.id])
        cls.granted = create_test_interactive_user(username="allloc_granted", roles=[cls.plain_role.id])
        assign_user_districts(cls.granted, [cls.d1.code])

    def setUp(self):
        caches["default"].clear()
        caches["location"].clear()
        clear_access_cache()

    # --- what a user reads, through each entry point of the location filter ---

    def rows(self):
        return OfficerVillage.objects.filter(location__in=[self.v1, self.v2])

    def by_location_filter(self, user):
        q = LocationManager().build_user_location_filter_query(
            user.i_user, prefix="location__parent__parent", loc_types=["D"]
        )
        return {row.location_id for row in self.rows().filter(q)}

    def by_location_filter_queryset(self, user):
        qs = LocationManager().build_user_location_filter_query(
            user.i_user, prefix="location__parent__parent", queryset=self.rows(), loc_types=["D"]
        )
        return {row.location_id for row in qs}

    def by_village_filter(self, user):
        q = LocationManager().build_user_village_filter_query(user.i_user, prefix="location")
        return {row.location_id for row in self.rows().filter(q)}

    def allowed_districts(self, user):
        return {self.d1.id, self.d2.id} & set(LocationManager().get_allowed_ids(user))

    def user_districts(self, user):
        return {self.d1.id, self.d2.id} & {d.location_id for d in UserDistrict.get_user_districts(user.i_user)}

    def location_queryset(self, user):
        ids = {self.v1.id, self.v2.id, self.d1.id, self.d2.id}
        return ids & set(Location.get_queryset(None, user).values_list("id", flat=True))

    def allowed_villages(self, user):
        return {v.id for v in (self.v1, self.v2) if LocationManager().is_allowed(user, [v.id])}

    def reads(self, user):
        return {
            "location_filter": self.by_location_filter(user),
            "location_filter_queryset": self.by_location_filter_queryset(user),
            "village_filter": self.by_village_filter(user),
            "allowed_ids": self.allowed_districts(user),
            "user_districts": self.user_districts(user),
            "location_queryset": self.location_queryset(user),
            "is_allowed": self.allowed_villages(user),
        }

    def every_district(self):
        return {
            "location_filter": {self.v1.id, self.v2.id},
            "location_filter_queryset": {self.v1.id, self.v2.id},
            "village_filter": {self.v1.id, self.v2.id},
            "allowed_ids": {self.d1.id, self.d2.id},
            "user_districts": {self.d1.id, self.d2.id},
            "location_queryset": {self.v1.id, self.v2.id, self.d1.id, self.d2.id},
            "is_allowed": {self.v1.id, self.v2.id},
        }

    def first_district_only(self):
        return {
            "location_filter": {self.v1.id},
            "location_filter_queryset": {self.v1.id},
            "village_filter": {self.v1.id},
            "allowed_ids": {self.d1.id},
            "user_districts": {self.d1.id},
            "location_queryset": {self.v1.id, self.d1.id},
            "is_allowed": {self.v1.id},
        }

    def nothing(self):
        return {key: set() for key in self.every_district()}


@override_settings(ROW_SECURITY=True)
class AllLocationsRightFilterTest(AllLocationsFixture):
    def test_right_is_declared(self):
        self.assertEqual(LocationConfig.gql_access_all_locations_perms, [str(ALL_LOCATIONS)])
        from location.apps import RIGHTS

        self.assertEqual(RIGHTS.django_perm_names("location", "accessAll"), ["location.access_all_location"])

    def test_holder_without_grant_reads_every_district(self):
        self.assertFalse(UserDistrict.objects.filter(user=self.holder.i_user).exists())
        self.assertEqual(self.every_district(), self.reads(self.holder))

    def test_holder_reads_what_a_superuser_reads(self):
        superuser = create_test_interactive_user(username="allloc_super")
        self.assertTrue(superuser.is_superuser)
        self.assertEqual(self.reads(superuser), self.reads(self.holder))
        self.assertEqual(
            set(LocationManager().get_allowed_ids(superuser)),
            set(LocationManager().get_allowed_ids(self.holder)),
        )

    def test_holder_who_is_an_officer_is_not_limited_to_its_villages(self):
        create_test_officer(custom_props={"code": "allloc_holder", "has_login": True}, villages=[self.v1])
        self.setUp()
        self.assertTrue(self.holder.i_user.is_officer)
        self.assertEqual({self.d1.id, self.d2.id}, self.allowed_districts(self.holder))

    def test_non_holder_without_grant_reads_nothing(self):
        self.assertEqual(self.nothing(), self.reads(self.plain))

    def test_non_holder_with_one_district_reads_that_district(self):
        self.assertEqual(self.first_district_only(), self.reads(self.granted))

    def test_members_of_a_deleted_role_are_not_unrestricted(self):
        self.assertTrue(is_unrestricted_for_locations(self.holder))
        stale = list(self.holder.i_user.rights)
        self.holder_role.delete_history()
        # cached rights that still list the right of the deleted role
        set_user_rights(self.holder.i_user.id, stale)
        self.assertIn(ALL_LOCATIONS, self.holder.i_user.rights)
        self.assertFalse(is_unrestricted_for_locations(self.holder))
        self.assertEqual(self.nothing(), self.reads(self.holder))

    def test_withdrawn_assignment_with_stale_rights_is_not_unrestricted(self):
        self.assertTrue(is_unrestricted_for_locations(self.holder))
        stale = list(self.holder.i_user.rights)
        # the holder's assignment to holder_role is expired, not deleted
        create_or_update_user_roles(self.holder.i_user, [self.plain_role.id], None)
        # cached rights read before the withdrawal commits
        set_user_rights(self.holder.i_user.id, stale)
        self.assertIn(ALL_LOCATIONS, self.holder.i_user.rights)
        self.assertFalse(is_unrestricted_for_locations(self.holder))
        self.assertEqual(self.nothing(), self.reads(self.holder))

    def health_facilities(self):
        first = create_test_health_facility("ALLLOCH1", self.d1.id)
        second = create_test_health_facility("ALLLOCH2", self.d2.id)
        return {first.id, second.id}

    def test_health_facility_queryset(self):
        ids = self.health_facilities()

        def reads(user):
            return ids & set(HealthFacility.get_queryset(None, user).values_list("id", flat=True))

        self.assertEqual(ids, reads(self.holder))
        self.assertEqual(set(), reads(self.plain))
        self.assertEqual(ids & set(HealthFacility.objects.filter(location=self.d1).values_list("id", flat=True)),
                         reads(self.granted))

    def test_health_facilities_str(self):
        ids = self.health_facilities()

        def reads(user):
            info = SimpleNamespace(context=SimpleNamespace(user=user))
            return ids & set(Query.resolve_health_facilities_str(None, info).values_list("id", flat=True))

        self.assertEqual(ids, reads(self.holder))
        self.assertEqual(set(), reads(self.plain))
        self.assertEqual(ids & set(HealthFacility.objects.filter(location=self.d1).values_list("id", flat=True)),
                         reads(self.granted))


@override_settings(ROW_SECURITY=True)
class AllLocationsRightGrantsNothingElseTest(AllLocationsFixture):
    def test_right_does_not_make_a_superuser(self):
        self.assertIn(ALL_LOCATIONS, self.holder.i_user.rights)
        self.assertFalse(self.holder.is_superuser)
        self.assertFalse(self.holder.i_user.is_superuser)

    def test_right_passes_no_location_mutation_right(self):
        for perms in (
            LocationConfig.gql_mutation_create_locations_perms,
            LocationConfig.gql_mutation_edit_locations_perms,
            LocationConfig.gql_mutation_move_location_perms,
            LocationConfig.gql_mutation_create_region_locations_perms,
            LocationConfig.gql_mutation_delete_locations_perms,
        ):
            self.assertFalse(self.holder.has_perms(perms), perms)
        with self.assertRaises(PermissionDenied):
            LocationService(self.holder)._check_users_locations_rights("D")

    def test_create_update_and_move_are_refused(self):
        ward1, ward2 = self.v1.parent, self.v2.parent
        errors = CreateLocationMutation.async_mutate(
            self.holder, code="ALLLOCNEW", name="New", type="V", parent_uuid=ward1.uuid
        )
        self.assertTrue(errors)
        self.assertFalse(Location.objects.filter(code="ALLLOCNEW").exists())

        errors = UpdateLocationMutation.async_mutate(
            self.holder, uuid=self.v1.uuid, code=self.v1.code, name="Renamed", type="V"
        )
        self.assertTrue(errors)
        self.assertEqual(self.v1.name, Location.objects.get(id=self.v1.id).name)

        errors = MoveLocationMutation.async_mutate(
            self.holder, uuid=self.v1.uuid, new_parent_uuid=ward2.uuid, code=self.v1.code
        )
        self.assertTrue(errors)
        self.assertEqual(ward1.id, Location.objects.get(id=self.v1.id).parent_id)


class AllLocationsRightSwitchesTest(AllLocationsFixture):
    """Whatever row security and no_location_check say, a holder reads what a superuser reads."""

    def assert_holder_reads_as_superuser(self):
        superuser = create_test_interactive_user(username="allloc_super")
        self.assertEqual(self.every_district(), self.reads(self.holder))
        self.assertEqual(self.reads(superuser), self.reads(self.holder))

    @override_settings(ROW_SECURITY=False)
    def test_row_security_off(self):
        self.assert_holder_reads_as_superuser()

    @override_settings(ROW_SECURITY=True)
    def test_no_location_check(self):
        with mock.patch.object(LocationConfig, "no_location_check", True):
            self.assert_holder_reads_as_superuser()

    def test_holder_officer_reads_as_superuser_officer(self):
        superuser = create_test_interactive_user(username="allloc_super")
        for login in ("allloc_holder", "allloc_super"):
            create_test_officer(custom_props={"code": login, "has_login": True}, villages=[self.v1])
        for row_security, no_location_check in ((True, False), (False, False), (True, True)):
            with self.subTest(row_security=row_security, no_location_check=no_location_check), \
                    override_settings(ROW_SECURITY=row_security), \
                    mock.patch.object(LocationConfig, "no_location_check", no_location_check):
                self.setUp()
                self.assertTrue(self.holder.i_user.is_officer)
                self.assertTrue(superuser.i_user.is_officer)
                self.assertEqual({self.d1.id, self.d2.id}, self.allowed_districts(superuser))
                self.assertEqual(self.allowed_districts(superuser), self.allowed_districts(self.holder))
                self.assertEqual(self.location_queryset(superuser), self.location_queryset(self.holder))


@override_settings(ROW_SECURITY=True)
class AllLocationsRightOtherUsersTest(AllLocationsFixture):
    def test_only_interactive_users_hold_it(self):
        self.assertTrue(is_unrestricted_for_locations(self.holder))
        self.assertTrue(is_unrestricted_for_locations(self.holder.i_user))
        self.assertFalse(is_unrestricted_for_locations(self.plain))
        self.assertFalse(is_unrestricted_for_locations(AnonymousUser()))
        officer = create_test_officer(custom_props={"code": "ALLLOCO9"})
        self.assertFalse(is_unrestricted_for_locations(officer))
        technical = create_test_technical_user(username="allloc_tech")
        self.assertFalse(is_unrestricted_for_locations(technical))
        self.assertFalse(is_unrestricted_for_locations(technical.t_user))

    def test_technical_user_keeps_its_answer(self):
        technical = create_test_technical_user(username="allloc_tech")
        self.assertEqual([], UserDistrict.get_user_districts(technical.t_user))
        self.assertEqual(Q(), LocationManager().build_user_location_filter_query(technical.t_user))


@override_settings(ROW_SECURITY=True)
class AllLocationsRightCacheTest(AllLocationsFixture):
    """The answer follows the right without any flush of the location cache."""

    def setUp(self):
        if get_cache_info("location")["backend_short"] != "LocMemCache":
            self.skipTest("needs the process-local cache of the test settings")
        super().setUp()
        patcher = async_mutations(False)  # coherent cache: entries are stored
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_cached_reads(self, expected):
        # read twice: the second read is served by whatever the first one cached
        self.assertEqual(expected, self.reads(self.granted))
        self.assertEqual(expected, self.reads(self.granted))

    def test_right_added_to_then_removed_from_a_role(self):
        self.assert_cached_reads(self.first_district_only())

        role_right = grant(self.plain_role)
        self.assert_cached_reads(self.every_district())

        role_right.validity_to = datetime.datetime.now()
        role_right.save()
        self.assert_cached_reads(self.first_district_only())

        grant(self.plain_role)
        self.assert_cached_reads(self.every_district())

        RoleRight.objects.filter(role=self.plain_role, right_id=ALL_LOCATIONS).delete()
        self.assert_cached_reads(self.first_district_only())

    def test_right_added_and_removed_through_the_role_service(self):
        self.assert_cached_reads(self.first_district_only())

        update_or_create_role(
            {"uuid": self.plain_role.uuid, "rights_id": [QUERY_LOCATIONS, ALL_LOCATIONS]}, self.granted
        )
        self.assert_cached_reads(self.every_district())

        # every right withdrawn: a queryset update, no RoleRight signal
        update_or_create_role({"uuid": self.plain_role.uuid, "rights_id": []}, self.granted)
        self.assert_cached_reads(self.first_district_only())

    def test_role_assigned_to_then_removed_from_the_user(self):
        self.assert_cached_reads(self.first_district_only())

        create_or_update_user_roles(self.granted.i_user, [self.plain_role.id, self.holder_role.id], None)
        self.assert_cached_reads(self.every_district())

        create_or_update_user_roles(self.granted.i_user, [self.plain_role.id], None)
        self.assert_cached_reads(self.first_district_only())

        create_or_update_user_roles(self.granted.i_user, [self.holder_role.id], None)
        self.assert_cached_reads(self.every_district())

        # every role withdrawn: a queryset update, no UserRole signal
        create_or_update_user_roles(self.granted.i_user, [], None)
        self.assert_cached_reads(self.first_district_only())

    def test_stale_rights_cached_before_commit_do_not_keep_a_withdrawn_right(self):
        self.assertEqual(self.every_district(), self.reads(self.holder))
        stale = list(self.holder.i_user.rights)
        self.assertIn(ALL_LOCATIONS, stale)
        with self.captureOnCommitCallbacks(execute=True):
            role_right = RoleRight.objects.get(role=self.holder_role, right_id=ALL_LOCATIONS)
            role_right.validity_to = datetime.datetime.now()
            role_right.save()
            # a request reading the committed rights before the withdrawal commits
            set_user_rights(self.holder.i_user.id, stale)
        self.assertIn(ALL_LOCATIONS, self.holder.i_user.rights)
        self.assertFalse(is_unrestricted_for_locations(self.holder))
        self.assertEqual(self.nothing(), self.reads(self.holder))

    def test_a_holder_pays_one_query_and_a_non_holder_none(self):
        def queries(user, expected):
            self.assertEqual(expected, is_unrestricted_for_locations(user.i_user))  # warms the rights cache
            with CaptureQueriesContext(connection) as context:
                self.assertEqual(expected, is_unrestricted_for_locations(user.i_user))
            return [query["sql"] for query in context.captured_queries]

        plain = queries(self.plain, False)
        holder = queries(self.holder, True)
        self.assertEqual(len(plain) + 1, len(holder), {"non-holder": plain, "holder": holder})
        self.assertEqual(0, sum('"tblRoleRight"' in sql for sql in plain), plain)
        self.assertEqual(1, sum('"tblRoleRight"' in sql for sql in holder), holder)

    def test_district_added_reaches_a_holder(self):
        self.assertEqual(self.every_district(), self.reads(self.holder))
        v3 = create_test_village({"code": "ALLLOCV3"})
        self.assertIn(v3.parent.parent_id, set(LocationManager().get_allowed_ids(self.holder)))
        self.assertIn(
            v3.parent.parent_id, {d.location_id for d in UserDistrict.get_user_districts(self.holder.i_user)}
        )


class AuditAllLocationsRightTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.district = create_test_village({"code": "ALLLOCAUD"}).parent.parent
        cls.central = create_test_role(["gql_query_locations_perms"], name="AllLocCentral")
        grant(cls.central)
        cls.user = create_test_interactive_user(username="allloc_aud_user", roles=[cls.central.id])
        gone = create_test_interactive_user(username="allloc_aud_gone", roles=[cls.central.id])
        gone.i_user.validity_to = datetime.datetime.now()
        gone.i_user.save()
        # a field user: districts, no right
        field = create_test_interactive_user(
            username="allloc_aud_field", roles=[create_test_role(["gql_query_locations_perms"], name="AllLocField").id]
        )
        assign_user_districts(field, [cls.district.code])

    def audit(self):
        out = StringIO()
        try:
            call_command("audit_all_locations_right", stdout=out)
        except CommandError as exc:
            return out.getvalue(), exc
        return out.getvalue(), None

    def test_lists_holding_roles_and_their_active_users(self):
        out, error = self.audit()
        self.assertIsNone(error, out)
        self.assertIn("All-locations right 121907: 1 role(s) hold it.", out)
        self.assertIn(f'role "AllLocCentral" (id {self.central.id}, uuid {self.central.uuid}): 1 active user(s)', out)
        self.assertNotIn("AllLocField", out)
        self.assertIn("No finding.", out)

    def test_flags_a_holder_with_district_grants(self):
        assign_user_districts(self.user, [self.district.code])
        out, error = self.audit()
        self.assertEqual(1, error.returncode, out)
        self.assertIn(
            f'FLAG user "allloc_aud_user" (id {self.user.i_user.id}) holds the right and has 1 valid district grant(s)',
            out,
        )
        self.assertNotIn("allloc_aud_field", out)

    def expect(self, *roles):
        return mock.patch.object(LocationConfig, "all_locations_expected_roles", [str(r.uuid) for r in roles])

    def test_flags_a_holding_role_outside_the_expected_list(self):
        stray = create_test_role(["gql_query_locations_perms"], name="AllLocStray")
        grant(stray)
        with self.expect(self.central):
            out, error = self.audit()
        self.assertEqual(1, error.returncode, out)
        self.assertIn(
            f'FLAG role "AllLocStray" (id {stray.id}, uuid {stray.uuid}) holds the right and is not in '
            "all_locations_expected_roles",
            out,
        )
        self.assertNotIn('FLAG role "AllLocCentral"', out)

        with self.expect(self.central, stray):
            out, error = self.audit()
        self.assertIsNone(error, out)

    def test_flags_a_holding_role_that_shares_the_name_of_an_expected_role(self):
        # create_test_role returns the existing role of that name: the twin is created directly
        twin = Role.objects.create(name="AllLocCentral", is_system=0, is_blocked=False, audit_user_id=-1)
        grant(twin)
        with self.expect(self.central):
            out, error = self.audit()
        self.assertEqual(1, error.returncode, out)
        self.assertIn(
            f'FLAG role "AllLocCentral" (id {twin.id}, uuid {twin.uuid}) holds the right and is not in '
            "all_locations_expected_roles",
            out,
        )
        self.assertNotIn(f'FLAG role "AllLocCentral" (id {self.central.id}', out)

    def test_expected_roles_given_by_name_match_no_role(self):
        with mock.patch.object(LocationConfig, "all_locations_expected_roles", ["AllLocCentral"]):
            out, error = self.audit()
        self.assertEqual(1, error.returncode, out)
        self.assertIn(f'FLAG role "AllLocCentral" (id {self.central.id}, uuid {self.central.uuid})', out)

    def test_expected_uuids_match_whatever_their_case(self):
        with mock.patch.object(
            LocationConfig, "all_locations_expected_roles", [f" {str(self.central.uuid).upper()} "]
        ):
            out, error = self.audit()
        self.assertIsNone(error, out)

    def test_flags_a_deleted_role_with_active_users(self):
        self.central.delete_history()
        out, error = self.audit()
        self.assertEqual(1, error.returncode, out)
        self.assertIn(
            f'FLAG role "AllLocCentral" (id {self.central.id}) holds the right, is deleted and has 1 active user(s)',
            out,
        )

    def test_flags_a_blocked_role_with_active_users(self):
        Role.objects.filter(id=self.central.id).update(is_blocked=True)
        out, error = self.audit()
        self.assertEqual(1, error.returncode, out)
        self.assertIn(
            f'FLAG role "AllLocCentral" (id {self.central.id}) holds the right, is blocked and has 1 active user(s)',
            out,
        )

    def test_does_not_flag_a_deleted_role_without_active_users(self):
        empty = create_test_role(["gql_query_locations_perms"], name="AllLocEmpty")
        grant(empty)
        empty.delete_history()
        out, error = self.audit()
        self.assertIsNone(error, out)
        self.assertIn(f'role "AllLocEmpty" (id {empty.id}, uuid {empty.uuid}, deleted): 0 active user(s)', out)

    def test_a_failure_exits_with_code_2(self):
        with mock.patch.object(RoleRight.objects, "filter", side_effect=DatabaseError("unreachable")):
            out, error = self.audit()
        self.assertEqual(2, error.returncode, out)
