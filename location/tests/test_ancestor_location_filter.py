from django.core.cache import caches
from django.db.models import Exists, OuterRef
from unittest.mock import patch

from django.test import TestCase

from location.models import HealthFacility, Location, location_level_count
from location.services import get_ancestor_location_filter
from location.test_helpers import create_test_health_facility, create_test_location


def _location(code, loc_type, parent=None, valid=True):
    return create_test_location(
        loc_type,
        valid=valid,
        custom_props={"code": code, "name": code, "parent": parent},
    )


class AncestorLocationFilterTest(TestCase):
    """
    Two synthetic trees side by side: a 3-level one under a region
    (province D / commune W / colline V) and a 4-level one that adds a zone Z
    between the commune and the colline.
    """

    @classmethod
    def setUpTestData(cls):
        caches["location"].clear()
        cls.region3 = _location("ALF-R3", "R")
        cls.province1 = _location("ALF-D1", "D", cls.region3)
        cls.commune1 = _location("ALF-W1", "W", cls.province1)
        cls.colline1 = _location("ALF-V1", "V", cls.commune1)
        cls.province2 = _location("ALF-D2", "D", cls.region3)
        cls.commune2 = _location("ALF-W2", "W", cls.province2)
        cls.colline2 = _location("ALF-V2", "V", cls.commune2)
        cls.closed_commune = _location("ALF-WX", "W", cls.province2, valid=False)
        cls.colline_of_closed = _location("ALF-VX", "V", cls.closed_commune)

        cls.region4 = _location("ALF-R4", "R")
        cls.province4 = _location("ALF-D4", "D", cls.region4)
        cls.commune4 = _location("ALF-W4", "W", cls.province4)
        cls.zone4 = _location("ALF-Z4", "Z", cls.commune4)
        cls.colline4 = _location("ALF-V4", "V", cls.zone4)

        cls.hf_colline1 = create_test_health_facility("ALFHF1", cls.colline1.id)
        cls.hf_colline2 = create_test_health_facility("ALFHF2", cls.colline2.id)
        cls.hf_colline4 = create_test_health_facility("ALFHF4", cls.colline4.id)

    def setUp(self):
        caches["location"].clear()

    def _locations(self, **kwargs):
        return set(
            Location.objects.filter(
                get_ancestor_location_filter(location_field="", **kwargs)
            ).values_list("code", flat=True)
        )

    def _facilities(self, *args, **kwargs):
        return set(
            HealthFacility.objects.filter(
                get_ancestor_location_filter(*args, **kwargs)
            ).values_list("code", flat=True)
        )

    def test_locations_under_a_province_of_the_three_level_tree(self):
        self.assertEqual(
            self._locations(ancestor_ids=[self.province1.id]),
            {"ALF-D1", "ALF-W1", "ALF-V1"},
        )

    def test_locations_under_a_commune_of_the_four_level_tree(self):
        self.assertEqual(
            self._locations(ancestor_ids=self.commune4.id),
            {"ALF-W4", "ALF-Z4", "ALF-V4"},
        )

    def test_colline_four_levels_below_its_region(self):
        self.assertEqual(
            self._facilities(self.region4.uuid), {"ALFHF4"}
        )
        self.assertIn("ALF-V4", self._locations(ancestor_ids=[self.region4.id]))

    def test_colline_under_its_province_in_both_trees(self):
        self.assertEqual(self._facilities(self.province1.uuid), {"ALFHF1"})
        self.assertEqual(self._facilities(self.province4.uuid), {"ALFHF4"})

    def test_ancestor_itself_left_out(self):
        self.assertEqual(
            self._locations(ancestor_ids=[self.province1.id], include_self=False),
            {"ALF-W1", "ALF-V1"},
        )

    def test_several_ancestors_by_uuid(self):
        self.assertEqual(
            self._facilities([self.province1.uuid, self.zone4.uuid]),
            {"ALFHF1", "ALFHF4"},
        )

    def test_ancestors_from_a_queryset(self):
        provinces = Location.objects.filter(code__in=["ALF-D2", "ALF-D4"]).values("id")
        self.assertEqual(
            self._facilities(ancestor_ids=provinces), {"ALFHF2", "ALFHF4"}
        )

    def test_closed_ancestor_matches_only_when_asked(self):
        self.assertEqual(self._locations(ancestor_ids=[self.closed_commune.id]), set())
        self.assertEqual(
            self._locations(ancestor_ids=[self.closed_commune.id], valid_ancestor=False),
            {"ALF-WX", "ALF-VX"},
        )

    def test_correlated_ancestor(self):
        provinces_with_facility = Location.objects.filter(
            code__startswith="ALF-D"
        ).filter(
            Exists(
                HealthFacility.objects.filter(
                    get_ancestor_location_filter(ancestor_ids=OuterRef("pk"))
                )
            )
        )
        self.assertEqual(
            set(provinces_with_facility.values_list("code", flat=True)),
            {"ALF-D1", "ALF-D2", "ALF-D4"},
        )

    def test_no_level_searched_matches_nothing(self):
        self.assertEqual(
            self._locations(ancestor_ids=[self.province1.id], levels=1, include_self=False),
            set(),
        )

    def test_one_kind_of_ancestor_is_required(self):
        with self.assertRaises(ValueError):
            get_ancestor_location_filter()
        with self.assertRaises(ValueError):
            get_ancestor_location_filter(self.province1.uuid, ancestor_ids=[self.province1.id])

    def test_levels_read_from_the_database_when_the_cache_holds_nothing(self):
        cached = location_level_count()
        with patch("location.models._cache_get", return_value=None):
            self.assertEqual(location_level_count(), cached)
            self.assertEqual(self._facilities(self.region4.uuid), {"ALFHF4"})
