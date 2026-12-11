from django.core.cache import caches
from django_redis.cache import RedisCache
import uuid
from core.models import CachedManager
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, connection
from django.dispatch import receiver
from django.db.models.signals import post_save, post_delete

from django.db.models.expressions import RawSQL
from core import models as core_models
from graphql import ResolveInfo
from .apps import LocationConfig
import logging
from django.db.models import Q

logger = logging.getLogger(__file__)
cache = caches["location"]


def allowed_micro_catchment_district_ids(user):
    """Return allowed Malawi district (R) IDs, or None when unrestricted.

    GraphQL lookups reuse scope on their request; raw-user calls stay fresh.
    """
    if isinstance(user, ResolveInfo):
        context = user.context
        request_user = context.user
        key = (
            request_user,
            settings.ROW_SECURITY,
            LocationConfig.no_location_check,
            getattr(request_user, "is_superuser", False),
        )
        scope = getattr(context, "_location_district_scope", None)
        if scope is None or scope[0] != key:
            # Raw-user calls (including mutation services) always re-read scope.
            scope = (key, allowed_micro_catchment_district_ids(request_user))
            context._location_district_scope = scope
        return scope[1]
    if (
        not settings.ROW_SECURITY
        or LocationConfig.no_location_check
        or getattr(user, "is_superuser", False)
    ):
        return None
    if getattr(user, "is_anonymous", True):
        return set()

    interactive_user = getattr(user, "_u", user)
    if not isinstance(interactive_user, core_models.InteractiveUser):
        return set()

    assignments = UserDistrict.objects.filter(
        user=interactive_user,
        validity_to__isnull=True,
        location__validity_to__isnull=True,
    ).values_list("location__type", "location_id", "location__parent_id")
    return {
        location_id if location_type == "R" else parent_id
        for location_type, location_id, parent_id in assignments
        if location_type == "R" or (location_type == "D" and parent_id)
    }


def free_cache_for_user(user_id="*"):
    # wildcard only supported for Redis
    if user_id == "*" and not isinstance(cache, RedisCache):
        cache.clear()
    else:
        cache_name = f"user_locations_{user_id}"
        cache.delete(cache_name)
        cache_name = f"user_districts_{user_id}"
        cache.delete(cache_name)


@receiver(post_save, sender=core_models.InteractiveUser)
@receiver(post_delete, sender=core_models.InteractiveUser)
def free_cache_post_user_save(sender, instance, **kwargs):
    free_cache_for_user(instance.id)


class LocationManager(CachedManager):
    def parents(self, location_id, loc_type=None):
        parents = Location.objects.raw(
            f"""
            WITH {"" if settings.MSSQL else "RECURSIVE"} CTE_PARENTS AS (
            SELECT
                "LocationId",
                "LocationType",
                "ParentLocationId"
            FROM
                "tblLocations"
            WHERE "LocationId" in ( %s )
            UNION ALL

            SELECT
                parent."LocationId",
                parent."LocationType",
                parent."ParentLocationId"
            FROM
                "tblLocations" parent
                INNER JOIN CTE_PARENTS leaf
                    ON parent."LocationId" = leaf."ParentLocationId"
            )
            SELECT * FROM CTE_PARENTS;
        """,
            (
                (
                    ",".join(map(str, location_id))
                    if isinstance(location_id, list)
                    else location_id
                ),
            ),
        )
        return self.get_location_from_ids((parents), loc_type) if loc_type else parents

    def allowed(self, user_id, loc_types=["R", "D", "W", "V"], strict=True, qs=False):
        recursive_keyword = "" if settings.MSSQL else "RECURSIVE"
        loc_type_list = "','".join(loc_types)

        # Clause for strict mode: include parent only if all children are assigned
        if strict:
            parent_filter = """
                SELECT parent."LocationId",
                       parent."LocationType",
                       parent."ParentLocationId"
                FROM "tblLocations" parent
                WHERE parent."LocationId" IN (
                    SELECT "ParentLocationId" FROM USER_LOC
                )
                AND (
                    SELECT COUNT(*) FROM USER_LOC ul
                    WHERE ul."ParentLocationId" = parent."LocationId"
                ) = (
                    SELECT COUNT(*) FROM "tblLocations" l
                    WHERE l."ParentLocationId" = parent."LocationId"
                    AND l."ValidityTo" IS NULL
                )
            """
        else:
            # Include direct parents unconditionally (but don't recurse from them)
            parent_filter = """
                SELECT parent."LocationId",
                       parent."LocationType",
                       parent."ParentLocationId"
                FROM "tblLocations" parent
                WHERE parent."LocationId" IN (
                    SELECT "ParentLocationId" FROM USER_LOC
                )
            """

        query = f"""
            WITH {recursive_keyword}
            USER_LOC AS (
                SELECT l."LocationId", l."ParentLocationId"
                FROM "tblUsersDistricts" ud
                JOIN "tblLocations" l ON ud."LocationId" = l."LocationId"
                WHERE ud."ValidityTo" IS NULL AND "UserID" = %s
            ),
            PARENTS AS (
                {parent_filter}
            ),
            CTE_RECURSE AS (
                -- Start recursion from assigned locations only
                SELECT l."LocationId", l."LocationType", l."ParentLocationId"
                FROM "tblLocations" l
                WHERE l."LocationId" IN (SELECT "LocationId" FROM USER_LOC)

                UNION ALL

                SELECT child."LocationId", child."LocationType", child."ParentLocationId"
                FROM "tblLocations" child
                JOIN CTE_RECURSE parent ON child."ParentLocationId" = parent."LocationId"
                WHERE child."ValidityTo" IS NULL
            ),
            ALL_LOCATIONS AS (
                SELECT * FROM CTE_RECURSE
                UNION
                SELECT * FROM PARENTS
            )
            SELECT DISTINCT "LocationId"
            FROM ALL_LOCATIONS
            WHERE "LocationType" IN ('{loc_type_list}')
        """

        if qs is not None:
            if settings.MSSQL:  # MSSQL don't support WITH in subqueries

                with connection.cursor() as cursor:
                    cursor.execute(query, (user_id,))
                    ids = cursor.fetchall()
                    location_allowed = Location.objects.filter(id__in=[x for x, in ids])
            else:
                location_allowed = Location.objects.filter(
                    id__in=RawSQL(query, (user_id,))
                )
        else:
            location_allowed = Location.objects.raw(query, (user_id,))

        return location_allowed

    def children(self, location_id, loc_type=None):
        children = Location.objects.raw(
            f"""
                WITH {"" if settings.MSSQL else "RECURSIVE"} CTE_CHILDREN AS (
                SELECT
                    "LocationId",
                    "LocationType",
                    "ParentLocationId",
                    0 as "Level"
                FROM
                    "tblLocations"
                WHERE "LocationId" in ( %s )
                UNION ALL

                SELECT
                    child."LocationId",
                    child."LocationType",
                    child."ParentLocationId",
                    parent."Level" + 1 as "Level"
                FROM
                    "tblLocations" child
                    INNER JOIN CTE_CHILDREN parent
                        ON child."ParentLocationId" = parent."LocationId"
                )
                SELECT * FROM CTE_CHILDREN;
            """,
            (
                (
                    ",".join(map(str, location_id))
                    if isinstance(location_id, list)
                    else location_id
                ),
            ),
        )
        return (
            self.get_location_from_ids((children), loc_type) if loc_type else children
        )

    def build_user_location_filter_query(
        self,
        user: core_models.InteractiveUser,
        prefix="location",
        queryset=None,
        loc_types=["R", "D", "W", "V"],
    ):
        q_allowed_location = None
        if not isinstance(user, core_models.InteractiveUser):
            logger.warning(f"Access without filter for user {user.id} ")
            if queryset is not None:
                return queryset
            else:
                return Q()
        elif not user.is_superuser:
            q_allowed_location = Q(
                (
                    f"{prefix}__in",
                    extend_allowed_locations(
                        self.get_allowed_ids(user), True, loc_types
                    ),
                )
            ) | Q((f"{prefix}__isnull", True))
            if queryset is not None:
                return queryset.filter(q_allowed_location)
            else:
                return q_allowed_location
        else:
            if queryset is not None:
                return queryset
            else:
                return Q()

    def get_location_from_ids(self, qsr, loc_type):
        if loc_type:
            return [x for x in list(qsr) if x.type == loc_type]
        return list(qsr)

    def get_allowed_ids(self, user, strict=True):
        if hasattr(user, '_u'):
            user = user._u
        cache_name = f"user_locations_{user.id}"
        allowed = cache.get(cache_name)
        if not allowed:
            # for CA
            if user.is_claim_admin and user.health_facility:
                allowed = [user.health_facility.location_id]
            elif user.is_officer:
                allowed = list(
                    OfficerVillage.objects.filter(
                        officer=core_models.Officer.objects.filter(
                            code=user.login_name, *core_models.Officer.filter_validity()
                        ).first(),
                        *OfficerVillage.filter_validity(),
                    ).values_list("location_id", flat=True)
                )
            else:
                allowed = [
                    d.location_id for d in UserDistrict(user).get_user_districts(user)
                ]
            cache.set(cache_name, allowed, None)
        return allowed

    def is_allowed(self, user, locations_id, strict=True):
        if LocationConfig.no_location_check or user.is_superuser or not settings.ROW_SECURITY:
            return True
        allowed = self.get_allowed_ids(user, strict)
        return all(
            [loc in extend_allowed_locations(allowed, strict) for loc in locations_id]
        )


def cache_location_graph(location_id=None):
    """Cache the location graph as a dictionary of edges."""
    locations = Location.objects.filter(
        Q(parent__isnull=False) | Q(type='R'),
        *Location.filter_validity(),
    )
    graph = {}
    location_types = {}
    for location in locations:
        parent_id = location.parent_id if location.parent_id else "root"
        if parent_id not in graph:
            graph[parent_id] = set()
        graph[parent_id].add(location.id)
        if location.type not in location_types:
            location_types[location.type] = set()
        location_types[location.type].add(location.id)

    cache.set("location_graph", graph, timeout=None)  # Cache indefinitely
    cache.set("location_types", location_types, timeout=None)


def cache_location_if_not_cached():
    if not cache.has_key("location_types"):
        cache_location_graph()


def extend_allowed_locations(location_pks, strict=True, loc_types=None):
    """
    Get underlying locations for given location PKs.
    If strict is False, also include parents.
    """
    if not isinstance(location_pks, list):
        logger.error(
            f"extend_allowed_locations is expecting a list but received {location_pks}"
        )
    cache_location_if_not_cached()
    graph = cache.get("location_graph")
    result_pks = set()
    to_visit = set(location_pks)
    visited = set()

    while to_visit:
        current = to_visit.pop()
        visited.add(current)
        result_pks.add(current)
        if current in graph:
            children = graph[current] - visited
            to_visit.update(children)

    if not strict:
        to_visit = set(location_pks)
        parents = set()
        while to_visit:
            current = to_visit.pop()
            for parent, children in graph.items():
                if current in children and parent != "root":
                    parents.add(parent)
                    to_visit.add(parent)
        result_pks.update(parents)
    if result_pks and loc_types:
        location_types = cache.get("location_types")
        location_types_search = set()
        for t in loc_types:
            if t in location_types:
                location_types_search.update(location_types[t])
        result_pks = [r for r in result_pks if r in location_types_search]

    # Fetch Location objects for the result PKs
    return result_pks


# Function to update the cache when Location objects are modified
def update_location_cache(sender, instance, location_id=None, **kwargs):
    cache_location_graph(location_id)


class Location(core_models.VersionedModel, core_models.ExtendableModel):
    objects = LocationManager()

    id = models.AutoField(db_column="LocationId", primary_key=True)
    uuid = models.CharField(
        db_column="LocationUUID", max_length=36, default=uuid.uuid4, unique=True
    )
    code = models.CharField(
        db_column="LocationCode", max_length=50, blank=True, null=True
    )
    name = models.CharField(
        db_column="LocationName", max_length=50, blank=True, null=True
    )
    parent = models.ForeignKey(
        "Location",
        models.DO_NOTHING,
        db_column="ParentLocationId",
        blank=True,
        null=True,
        related_name="children",
    )
    type = models.CharField(db_column="LocationType", max_length=1)
    male_population = models.IntegerField(
        db_column="MalePopulation", blank=True, null=True
    )
    female_population = models.IntegerField(
        db_column="FemalePopulation", blank=True, null=True
    )
    other_population = models.IntegerField(
        db_column="OtherPopulation", blank=True, null=True
    )
    families = models.IntegerField(db_column="Families", blank=True, null=True)

    # rowid = models.TextField(db_column='RowId')
    audit_user_id = models.IntegerField(db_column="AuditUserId", blank=True, null=True)

    def __str__(self):
        return self.code + " " + self.name

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = cls.filter_queryset(queryset)
        # GraphQL calls with an info object while Rest calls with the user itself
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)

        if (
            settings.ROW_SECURITY
            and not LocationConfig.no_location_check
            and not user.is_superuser
        ):
            if user.is_officer:
                from core.models import Officer

                return (
                    Officer.objects.filter(
                        code=user.username, has_login=True, validity_to__isnull=True
                    )
                    .get()
                    .officer_allowed_locations
                )
            elif user.is_claim_admin:
                from core.models.user import ClaimAdmin

                return (
                    ClaimAdmin.objects.filter(
                        code=user.username, has_login=True, validity_to__isnull=True
                    )
                    .get()
                    .officer_allowed_locations
                )
            else:
                return cls.objects.allowed(user.i_user_id, qs=True, strict=False)
        return queryset

    @staticmethod
    def build_user_location_filter_query(
        cls, user: core_models.InteractiveUser, queryset=None
    ):
        return cls.objects.build_user_location_filter_query(user, queryset=queryset)

    class Meta:
        managed = True
        db_table = "tblLocations"


class Hotspot(core_models.VersionedModel, core_models.ExtendableModel):
    id = models.AutoField(db_column="HotspotId", primary_key=True)
    uuid = models.CharField(
        db_column="HotspotUUID", max_length=36, default=uuid.uuid4, unique=True
    )
    code = models.CharField(db_column="HotspotCode", max_length=50, unique=True)
    name = models.CharField(db_column="HotspotName", max_length=100)
    description = models.TextField(
        db_column="HotspotDescription", blank=True, null=True
    )
    audit_user_id = models.IntegerField(
        db_column="AuditUserID", blank=True, null=True
    )
    micro_catchment = models.ForeignKey(
        "MicroCatchment",
        db_column="MicroCatchmentId",
        on_delete=models.CASCADE,
        related_name="hotspots",
    )
    legacy_id = models.IntegerField(db_column="LegacyID", blank=True, null=True)

    def __str__(self):
        return self.code or self.name

    @property
    def villages(self):
        # Villages linked through the HotspotVillage table (active links only).
        return Location.objects.filter(
            *Location.filter_validity(),
            hotspot_links__hotspot=self,
            hotspot_links__validity_to__isnull=True,
        )

    class Meta:
        managed = True
        db_table = "tblHotspots"

    @classmethod
    def get_queryset(cls, queryset, user):
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if queryset is None:
            queryset = cls.objects.filter(*cls.filter_validity())
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)
        district_ids = allowed_micro_catchment_district_ids(user)
        if district_ids is not None:
            return queryset.filter(micro_catchment__district_id__in=district_ids)
        return queryset


class HotspotVillage(core_models.VersionedModel):
    """Link table for Hotspot to its villages (Location type V).

    Uses an explicit through-model (not a Django M2M) because the core pre_save
    validator accesses M2M descriptors on unsaved VersionedModel instances,
    which fails on create.
    """
    id = models.AutoField(db_column="HotspotVillageId", primary_key=True)
    hotspot = models.ForeignKey(
        Hotspot,
        models.CASCADE,
        db_column="HotspotId",
        related_name="village_links",
    )
    location = models.ForeignKey(
        Location,
        models.CASCADE,
        db_column="LocationId",
        limit_choices_to={"type": "V"},
        related_name="hotspot_links",
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID", blank=True, null=True)

    class Meta:
        managed = True
        db_table = "tblHotspotVillages"


class HealthFacilityLegalForm(models.Model):
    code = models.CharField(db_column="LegalFormCode", primary_key=True, max_length=1)
    legal_form = models.CharField(db_column="LegalForms", max_length=50)
    sort_order = models.IntegerField(db_column="SortOrder", blank=True, null=True)
    alt_language = models.CharField(
        db_column="AltLanguage", max_length=50, blank=True, null=True
    )

    class Meta:
        managed = True
        db_table = "tblLegalForms"


class HealthFacilitySubLevel(models.Model):
    code = models.CharField(db_column="HFSublevel", primary_key=True, max_length=1)
    health_facility_sub_level = models.CharField(
        db_column="HFSublevelDesc", max_length=50, blank=True, null=True
    )
    sort_order = models.IntegerField(db_column="SortOrder", blank=True, null=True)
    alt_language = models.CharField(
        db_column="AltLanguage", max_length=50, blank=True, null=True
    )

    class Meta:
        managed = True
        db_table = "tblHFSublevel"


class HealthFacility(core_models.VersionedModel, core_models.ExtendableModel):
    class HealthFacilityStatus(models.TextChoices):
        ACTIVE = "AC"
        INACTIVE = "IN"
        DELISTED = "DE"
        IDLE = "ID"

    id = models.AutoField(db_column="HfID", primary_key=True)
    uuid = models.CharField(
        db_column="HfUUID", max_length=36, default=uuid.uuid4, unique=True
    )

    code = models.CharField(db_column="HFCode", max_length=8)
    name = models.CharField(db_column="HFName", max_length=100)
    acc_code = models.CharField(
        db_column="AccCode", max_length=25, blank=True, null=True
    )
    legal_form = models.ForeignKey(
        HealthFacilityLegalForm,
        models.DO_NOTHING,
        db_column="LegalForm",
        related_name="health_facilities",
    )
    level = models.CharField(db_column="HFLevel", max_length=1)
    sub_level = models.ForeignKey(
        HealthFacilitySubLevel,
        models.DO_NOTHING,
        db_column="HFSublevel",
        blank=True,
        null=True,
        related_name="health_facilities",
    )
    location = models.ForeignKey(Location, models.DO_NOTHING, db_column="LocationId")
    address = models.CharField(
        db_column="HFAddress", max_length=100, blank=True, null=True
    )
    phone = models.CharField(db_column="Phone", max_length=50, blank=True, null=True)
    fax = models.CharField(db_column="Fax", max_length=50, blank=True, null=True)
    email = models.CharField(db_column="eMail", max_length=50, blank=True, null=True)

    care_type = models.CharField(db_column="HFCareType", max_length=1)

    services_pricelist = models.ForeignKey(
        "medical_pricelist.ServicesPricelist",
        models.DO_NOTHING,
        db_column="PLServiceID",
        blank=True,
        null=True,
        related_name="health_facilities",
    )
    items_pricelist = models.ForeignKey(
        "medical_pricelist.ItemsPricelist",
        models.DO_NOTHING,
        db_column="PLItemID",
        blank=True,
        null=True,
        related_name="health_facilities",
    )
    offline = models.BooleanField(db_column="OffLine", default=False)
    # row_id = models.BinaryField(db_column='RowID', blank=True, null=True)
    audit_user_id = models.IntegerField(db_column="AuditUserID")
    contract_start_date = models.DateField(
        db_column="ContractStartDate", blank=True, null=True
    )
    contract_end_date = models.DateField(
        db_column="ContractEndDate", blank=True, null=True
    )
    status = models.CharField(
        max_length=2,
        choices=HealthFacilityStatus.choices,
        default=HealthFacilityStatus.ACTIVE,
    )

    def __str__(self):
        return self.code + " " + self.name

    @classmethod
    def get_queryset(cls, queryset, user, **kwargs):
        # GraphQL calls with an info object while Rest calls with the user itself
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if (
            user.has_perms(
                LocationConfig.gql_query_health_facilities_perms
            ) and queryset is None
        ):
            queryset = HealthFacility.objects
        else:
            queryset = cls.filter_queryset(queryset)
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)
        if settings.ROW_SECURITY and not user._u.is_superuser:
            return LocationManager().build_user_location_filter_query(
                user._u, queryset=queryset, loc_types=["D"]
            )
        return queryset

    class Meta:
        managed = True
        db_table = "tblHF"

    LEVEL_HEALTH_CENTER = "C"
    LEVEL_DISPENSARY = "D"
    LEVEL_HOSPITAL = "H"

    CARE_TYPE_IN_PATIENT = "I"
    CARE_TYPE_OUT_PATIENT = "O"
    CARE_TYPE_BOTH = "B"


class HealthFacilityCatchment(models.Model):
    id = models.AutoField(db_column="HFCatchmentId", primary_key=True)
    legacy_id = models.IntegerField(db_column="LegacyId", blank=True, null=True)
    health_facility = models.ForeignKey(
        HealthFacility, models.DO_NOTHING, db_column="HFID", related_name="catchments"
    )
    location = models.ForeignKey(
        Location, models.DO_NOTHING, db_column="LocationId", related_name="catchments"
    )
    catchment = models.IntegerField(db_column="Catchment", blank=True, null=True)
    validity_from = models.DateTimeField(
        db_column="ValidityFrom", blank=True, null=True
    )
    validity_to = models.DateTimeField(db_column="ValidityTo", blank=True, null=True)

    audit_user_id = models.IntegerField(db_column="AuditUserId", blank=True, null=True)

    class Meta:
        managed = True
        db_table = "tblHFCatchment"


class UserDistrict(core_models.VersionedModel):
    id = models.AutoField(db_column="UserDistrictID", primary_key=True)
    user = models.ForeignKey(
        core_models.InteractiveUser, models.DO_NOTHING, db_column="UserID"
    )
    location = models.ForeignKey(Location, models.DO_NOTHING, db_column="LocationId")
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblUsersDistricts"

    @classmethod
    def get_user_districts(cls, user):
        """
        Retrieve the list of UserDistricts for a user, the locations are prefetched on two levels.
        :param user: InteractiveUser to filter on
        :return: UserDistrict *objects*
        """
        if hasattr(user, "_u"):
            user = user._u
        cachestringkey = f"user_districts_{user.id}"
        if LocationConfig.no_location_check:
            cachestringkey = "user_districts_all"
        cachedata = cache.get(cachestringkey)
        districts = []
        if cachedata is None:
            cache_location_if_not_cached()
            cache_location_type = cache.get("location_types")
            cachedata = []
            if user.is_superuser or LocationConfig.no_location_check:
                for loc in cache_location_type['D']:
                    cachedata.append([0, loc])
            elif not isinstance(user, core_models.InteractiveUser):
                if isinstance(user, core_models.TechnicalUser):
                    logger.warning(
                        f"get_user_districts called with a technical user `{user.username}`. "
                        "We'll return an empty list, but it should be handled before reaching here."
                    )
            else:
                districts = (
                    UserDistrict.objects.filter(
                        user=user,
                        location__type="D",
                        location__parent__isnull=False,
                        *UserDistrict.filter_validity(),
                        *Location.filter_validity(prefix="location__"),
                    )
                    .order_by("location__parent__name", "location__name")
                )
            for d in districts:
                cachedata.append([d.id, d.location_id])
            cache.set(cachestringkey, cachedata)
        if not districts and cachedata:
            location_ids = [d[1] for d in cachedata]
            locations = {loc.id: loc for loc in Location.objects.filter(id__in=location_ids)}

            parent_ids = {
                loc.parent_id for loc in locations.values()
                if loc and loc.parent_id
            }
            parents = {loc.id: loc for loc in Location.objects.filter(id__in=parent_ids)}

            for district_id, loc_id in cachedata:
                location = locations.get(loc_id)
                if not location:
                    logger.warning(f"Location ID {loc_id} could not be found even after fallback")
                    continue
                if location.parent_id:
                    location.parent = parents.get(location.parent_id)
                districts.append(UserDistrict(id=district_id, user=user, location=location))

        return districts

    @classmethod
    def get_user_locations(cls, user):
        """
        Retrieve the list of Locations in the UserDistricts of a certain user.
        :param user: InteractiveUser to filter on
        :return: Location objects to filter on.
        """
        if not core_models.InteractiveUser.is_interactive_user(user):
            return Location.objects.none()
        return (
            Location.objects.filter(*Location.filter_validity())
            .filter(parent__parent__userdistrict__user=user.i_user)
            .order_by("name")
        )

    @classmethod
    def get_queryset(cls, queryset, user):
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)
        if settings.ROW_SECURITY:
            pass
        return queryset


@receiver(post_save, sender=UserDistrict)
@receiver(post_delete, sender=UserDistrict)
def free_cache_post_user_district_save(sender, instance, **kwargs):
    free_cache_for_user(instance.user_id)


@receiver(post_save, sender=Location)
def location_changed(sender, instance, **kwargs):
    update_location_cache(sender, instance, **kwargs)
    free_cache_for_user()


@receiver(post_delete, sender=Location)
def location_deleted(sender, instance, **kwargs):
    cache.delete(f"location_{instance.id}")
    update_location_cache(sender, instance, location_id=instance.id, **kwargs)
    free_cache_for_user()


class OfficerVillage(core_models.VersionedModel):
    id = models.AutoField(db_column="OfficerVillageId", primary_key=True)
    officer = models.ForeignKey(
        core_models.Officer,
        models.CASCADE,
        db_column="OfficerId",
        related_name="officer_villages",
    )
    location = models.ForeignKey(
        Location,
        models.CASCADE,
        db_column="LocationId",
        related_name="officer_villages",
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblOfficerVillages"

    @classmethod
    def get_queryset(cls, queryset, user):
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)
        if settings.ROW_SECURITY:
            pass
        return queryset


class MicroCatchment(core_models.VersionedModel):
    id = models.AutoField(db_column="MicroCatchmentId", primary_key=True)
    uuid = models.CharField(db_column="MicroCatchmentUUID", max_length=36, default=uuid.uuid4, unique=True)
    code = models.CharField(db_column="Code", max_length=50)
    name = models.CharField(db_column="Name", max_length=255)
    type = models.CharField(db_column="Type", max_length=50, null=True, blank=True)
    district = models.ForeignKey(
        Location,
        models.DO_NOTHING,
        db_column="DistrictId",
        null=True,
        blank=True,
        related_name="micro_catchments",
        # District = top level of the Malawi hierarchy (Location type R).
        limit_choices_to={"type": "R"},
    )
    date_from = models.DateField(db_column="DateFrom", null=True, blank=True)
    date_to = models.DateField(db_column="DateTo", null=True, blank=True)
    max_beneficiaries = models.IntegerField(db_column="MaxBeneficiaries", null=True, blank=True)
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblMicroCatchments"
        constraints = [
            models.UniqueConstraint(
                fields=["code"],
                condition=Q(validity_to__isnull=True),
                name="unique_active_micro_catchment_code",
            ),
        ]

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.objects
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)
        district_ids = allowed_micro_catchment_district_ids(user)
        if district_ids is not None:
            return queryset.filter(district_id__in=district_ids)
        return queryset


class MsrLocationReference(models.Model):
    """Stable MSR identity and publication state; signed access URLs are transient."""

    id = models.AutoField(primary_key=True)
    source_instance = models.CharField(max_length=100)
    msr_type = models.CharField(max_length=50)
    msr_id = models.PositiveBigIntegerField()
    code = models.CharField(max_length=100)
    name = models.CharField(max_length=255)
    district_msr_id = models.PositiveBigIntegerField(null=True, blank=True)
    parents = models.JSONField(default=list, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    point_status = models.CharField(max_length=30, null=True, blank=True)
    is_micro = models.BooleanField(null=True, blank=True)
    geometry_relation = models.CharField(max_length=50, null=True, blank=True)
    geometry_sha256 = models.CharField(max_length=64, null=True, blank=True)
    geometry_source = models.CharField(max_length=255, null=True, blank=True)
    geojson_updated_at = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveBigIntegerField(default=0)
    boundary_status = models.CharField(max_length=30, default="unavailable")
    location = models.ForeignKey(Location, models.PROTECT, null=True, blank=True, related_name="msr_references")
    micro_catchment = models.ForeignKey(
        MicroCatchment, models.PROTECT, null=True, blank=True, related_name="msr_references",
    )
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "location_msr_reference"
        constraints = [
            models.UniqueConstraint(fields=["source_instance", "msr_type", "msr_id"], name="location_msr_identity_unique"),
            models.CheckConstraint(
                check=Q(location__isnull=True) | Q(micro_catchment__isnull=True),
                name="location_msr_single_target",
            ),
        ]


class MsrCatchmentVillage(models.Model):
    """Membership verified by MSR's relationship endpoint, never by containment."""

    id = models.AutoField(primary_key=True)
    catchment = models.ForeignKey(MsrLocationReference, models.CASCADE, related_name="village_memberships")
    village = models.OneToOneField(MsrLocationReference, models.CASCADE, related_name="catchment_membership")
    synced_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "location_msr_catchment_village"


class MicroCatchmentTA(core_models.VersionedModel):
    """Link table for Micro Catchment to Traditional Authority (Location type D)"""
    id = models.AutoField(db_column="MicroCatchmentTAId", primary_key=True)
    micro_catchment = models.ForeignKey(
        MicroCatchment,
        models.CASCADE,
        db_column="MicroCatchmentId",
        related_name="traditional_authorities",
    )
    location = models.ForeignKey(
        Location,
        models.CASCADE,
        db_column="LocationId",
        related_name="micro_catchments_ta",
        # TA = Location type D under the Malawi hierarchy.
        limit_choices_to={"type": "D"},
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblMicroCatchmentTA"


class MicroCatchmentGVH(core_models.VersionedModel):
    """Link table for Micro Catchment to GVH (Group Village Headman, Location type W)"""
    id = models.AutoField(db_column="MicroCatchmentGVHId", primary_key=True)
    micro_catchment = models.ForeignKey(
        MicroCatchment,
        models.CASCADE,
        db_column="MicroCatchmentId",
        related_name="gvhs",
    )
    location = models.ForeignKey(
        Location,
        models.CASCADE,
        db_column="LocationId",
        related_name="micro_catchments_gvh",
        # GVH = Location type W under the Malawi hierarchy.
        limit_choices_to={"type": "W"},
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblMicroCatchmentGVH"


class MicroCatchmentCatchment(core_models.VersionedModel):
    id = models.AutoField(db_column="MicroCatchmentCatchmentId", primary_key=True)
    micro_catchment = models.ForeignKey(
        MicroCatchment,
        models.CASCADE,
        db_column="MicroCatchmentId",
        related_name="catchment_links",
    )
    catchment = models.ForeignKey(
        "Catchment",
        models.CASCADE,
        db_column="CatchmentId",
        related_name="micro_catchment_links",
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblMicroCatchmentCatchments"
        constraints = [
            models.UniqueConstraint(
                fields=("micro_catchment", "catchment"),
                condition=Q(validity_to__isnull=True),
                name="location_unique_active_micro_catchment_catchment",
            ),
        ]


class Catchment(core_models.VersionedModel):
    id = models.AutoField(db_column="CatchmentId", primary_key=True)
    uuid = models.CharField(
        db_column="CatchmentUUID",
        max_length=36,
        default=uuid.uuid4,
        unique=True,
    )
    code = models.CharField(db_column="Code", max_length=50)
    name = models.CharField(db_column="Name", max_length=255)
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblCatchments"
        constraints = [
            models.UniqueConstraint(
                fields=("code",),
                condition=Q(validity_to__isnull=True),
                name="location_unique_active_catchment_code",
            ),
        ]

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.objects
        scope_user = user
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)
        district_ids = allowed_micro_catchment_district_ids(scope_user)
        if district_ids is not None:
            # An IN subquery avoids duplicate catchments for multiple assignments
            # and permits select_for_update() on the outer query during mutations.
            links = CatchmentDistrict.objects.filter(
                validity_to__isnull=True,
                location_id__in=district_ids,
                location__type="R",
                location__validity_to__isnull=True,
            )
            return queryset.filter(pk__in=links.values("catchment_id"))
        return queryset


class CatchmentDistrict(core_models.VersionedModel):
    id = models.AutoField(db_column="CatchmentDistrictId", primary_key=True)
    catchment = models.ForeignKey(
        Catchment,
        models.CASCADE,
        db_column="CatchmentId",
        related_name="district_links",
    )
    location = models.ForeignKey(
        Location,
        models.CASCADE,
        db_column="LocationId",
        related_name="catchment_links",
        limit_choices_to={"type": "R"},
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.objects
        district_ids = allowed_micro_catchment_district_ids(user)
        if district_ids is not None:
            return queryset.filter(
                validity_to__isnull=True,
                location_id__in=district_ids,
                location__type="R",
                location__validity_to__isnull=True,
            )
        return queryset

    class Meta:
        managed = True
        db_table = "tblCatchmentDistricts"
        constraints = [
            models.UniqueConstraint(
                fields=("catchment", "location"),
                condition=Q(validity_to__isnull=True),
                name="location_unique_active_catchment_district",
            ),
        ]


class LocationMutation(core_models.UUIDModel):
    location = models.ForeignKey(Location, models.DO_NOTHING, related_name="mutations")
    mutation = models.ForeignKey(
        core_models.MutationLog, models.DO_NOTHING, related_name="locations"
    )

    class Meta:
        managed = True
        db_table = "location_LocationMutation"


class HealthFacilityMutation(core_models.UUIDModel):
    health_facility = models.ForeignKey(
        HealthFacility, models.DO_NOTHING, related_name="mutations"
    )
    mutation = models.ForeignKey(
        core_models.MutationLog, models.DO_NOTHING, related_name="health_facilities"
    )

    class Meta:
        managed = True
        db_table = "location_HealthFacilityMutation"


class Cluster(core_models.VersionedModel):
    """A cluster belonging to exactly one traditional authority."""

    id = models.AutoField(db_column="ClusterId", primary_key=True)
    uuid = models.CharField(
        db_column="ClusterUUID", max_length=36, default=uuid.uuid4, unique=True
    )
    code = models.CharField(db_column="Code", max_length=50)
    name = models.CharField(db_column="Name", max_length=255)
    traditional_authority = models.ForeignKey(
        Location,
        on_delete=models.PROTECT,
        db_column="TraditionalAuthorityId",
        related_name="clusters",
        limit_choices_to={"type": "D"},
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID")

    class Meta:
        managed = True
        db_table = "tblClusters"

    def __str__(self):
        return self.code or self.name

    @classmethod
    def get_queryset(cls, queryset, user):
        queryset = queryset if queryset is not None else cls.objects.all()
        if getattr(user, "is_anonymous", True):
            return queryset.none()
        district_ids = allowed_micro_catchment_district_ids(user)
        if district_ids is not None:
            queryset = queryset.filter(traditional_authority__parent_id__in=district_ids)
        return queryset

    def clean(self):
        super().clean()
        if not self.traditional_authority_id:
            raise ValidationError({
                "traditional_authority": "A traditional authority is required."
            })
        if not Location.objects.filter(
            pk=self.traditional_authority_id, type="D"
        ).exists():
            raise ValidationError({
                "traditional_authority": "Select a traditional authority."
            })

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)


class Zone(core_models.VersionedModel, core_models.ExtendableModel):
    id = models.AutoField(db_column="ZoneId", primary_key=True)
    uuid = models.CharField(
        db_column="ZoneUUID", max_length=36, default=uuid.uuid4, unique=True
    )
    code = models.CharField(db_column="ZoneCode", max_length=50, unique=True)
    name = models.CharField(db_column="ZoneName", max_length=100)
    description = models.TextField(
        db_column="ZoneDescription", blank=True, null=True
    )
    audit_user_id = models.IntegerField(
        db_column="AuditUserID", blank=True, null=True
    )
    cluster = models.ForeignKey(
        "Cluster",
        db_column="ClusterId",
        on_delete=models.PROTECT,
        related_name="zones",
        null=True,
        blank=True,
    )
    legacy_id = models.IntegerField(db_column="LegacyID", blank=True, null=True)

    def __str__(self):
        return self.code or self.name

    @property
    def villages(self):
        # Villages linked through the ZoneVillage table (active links only).
        return Location.objects.filter(
            *Location.filter_validity(),
            zone_links__zone=self,
            zone_links__validity_to__isnull=True,
        )

    class Meta:
        managed = True
        db_table = "tblZones"

    @classmethod
    def get_queryset(cls, queryset, user):
        if isinstance(user, ResolveInfo):
            user = user.context.user
        if queryset is None:
            queryset = cls.objects.filter(*cls.filter_validity())
        if settings.ROW_SECURITY and user.is_anonymous:
            return queryset.filter(id=-1)
        district_ids = allowed_micro_catchment_district_ids(user)
        if district_ids is not None:
            return queryset.filter(cluster__traditional_authority__parent_id__in=district_ids)
        return queryset


class ZoneVillage(core_models.VersionedModel):
    """Link table for Zone to its villages (Location type V).

    Uses an explicit through-model (not a Django M2M) because the core pre_save
    validator accesses M2M descriptors on unsaved VersionedModel instances,
    which fails on create.
    """
    id = models.AutoField(db_column="ZoneVillageId", primary_key=True)
    zone = models.ForeignKey(
        Zone,
        models.CASCADE,
        db_column="ZoneId",
        related_name="village_links",
    )
    location = models.ForeignKey(
        Location,
        models.CASCADE,
        db_column="LocationId",
        limit_choices_to={"type": "V"},
        related_name="zone_links",
    )
    audit_user_id = models.IntegerField(db_column="AuditUserID", blank=True, null=True)

    class Meta:
        managed = True
        db_table = "tblZoneVillages"


class GeographicFeature(models.Model):
    """Accepted local geography, independent of any upstream provider/API."""
    id = models.AutoField(primary_key=True)
    source_instance = models.CharField(max_length=100)
    external_type = models.CharField(max_length=80)
    external_id = models.CharField(max_length=100)
    kind = models.CharField(max_length=80)
    name = models.CharField(max_length=255)
    code = models.CharField(max_length=100)
    district = models.ForeignKey(Location, models.DO_NOTHING, null=True, blank=True, related_name='+')
    location = models.ForeignKey(Location, models.DO_NOTHING, null=True, blank=True, related_name='+')
    micro_catchment = models.ForeignKey(MicroCatchment, models.DO_NOTHING, null=True, blank=True, related_name='+')
    parent_keys = models.JSONField(default=list)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    point_status = models.CharField(max_length=80, null=True, blank=True)
    observed_revision = models.PositiveBigIntegerField(default=0)
    geometry_revision = models.PositiveBigIntegerField(null=True, blank=True)
    geometry = models.JSONField(null=True, blank=True)
    geometry_hash = models.CharField(max_length=64, null=True, blank=True)
    geometry_relation = models.CharField(max_length=80, null=True, blank=True)
    geometry_source = models.CharField(max_length=255, null=True, blank=True)
    publication_status = models.CharField(max_length=80, default='unavailable')
    refresh_status = models.CharField(max_length=80, default='not_downloaded')
    synced_at = models.DateTimeField(null=True, blank=True)
    geometry_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'location_geographic_feature'
        constraints = [models.UniqueConstraint(fields=['source_instance','external_type','external_id'], name='location_geo_external_unique')]


class GeographicMembership(models.Model):
    """Imported coverage relationships; never inferred from geometry."""
    id = models.AutoField(primary_key=True)
    parent = models.ForeignKey(GeographicFeature, models.CASCADE, related_name='coverage_memberships')
    child = models.OneToOneField(GeographicFeature, models.CASCADE, related_name='coverage_membership')
    verified_at = models.DateTimeField()

    class Meta:
        db_table = 'location_geographic_membership'
