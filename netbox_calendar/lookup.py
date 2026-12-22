"""
Which objects an event is about, and which events are about an object.

An event's links (EventObject) are read as targeting rules:

- Links to a site, location, region, site group, rack, cluster, device
  role, device type, manufacturer, platform, tenant, tag or VLAN are *criteria*
  that pick devices and VMs. Different kinds AND together, several of one kind
  OR together: role "access" or "core", and location "Floor 2".
- Devices, VMs and any other object (circuit, interface, ...) linked one by
  one are always included, whatever the criteria say. With the roll-up a
  picked component takes in its device or VM, and a picked cable the
  devices at the far ends of its traced path (patch panels passed through).
- Excluded links (EventObject.exclude) take devices and VMs back out:
  an excluded location leaves out every device in it, also one picked by hand.
- A filter of devices or VMs is one more criterion; a filter of any other
  type lists the objects it matches.

Criteria cover devices only with the scope_rollup setting. Without it a
link concerns just the linked object. concerns() answers the rule for one
object, affected_devices() and affected_vms() for every device or VM at
once; they must agree.
"""
from collections import OrderedDict

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q, prefetch_related_objects
from django.http import QueryDict
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from netbox.registry import registry

from .models import Event
from .plugin_settings import get_setting

# Query parameters of list views that are not filters.
NOT_FILTERS = {'page', 'per_page', 'sort', 'export', 'embedded', 'ordering', 'brief', 'fields', 'omit'}

#: Objects of these types may be excluded: criteria types, devices and VMs.
DEVICE_LABELS = ('dcim.device', 'virtualization.virtualmachine')


def linkable_types():
    """
    Object types events can be linked to and filtered by: NetBox objects
    (those that can be bookmarked), this plugin's own left out, and tags (a
    condition on devices and VMs). The event form and the REST API use the same list.
    """
    from core.models import ObjectType

    linkable = ObjectType.objects.with_feature('bookmarks').exclude(app_label='netbox_calendar').values('pk')
    return ContentType.objects.filter(
        Q(pk__in=linkable) | Q(app_label='extras', model='tag'),
    ).order_by('app_label', 'model')


def filterset_for(model):
    """NetBox's filter set of `model`, or None."""
    if model is None:
        return None
    return registry['filtersets'].get(model._meta.label_lower)


def _query(text):
    query = QueryDict((text or '').strip().lstrip('?'), mutable=True)
    for key in NOT_FILTERS:
        query.pop(key, None)
    return query


def filter_error(model, text):
    """Why `text` is not a usable filter of `model`, or None."""
    filterset_class = filterset_for(model)
    if filterset_class is None:
        return _('Objects of this type cannot be filtered.')
    query = _query(text)
    if not query:
        return _('The filter is empty.')
    # A misspelled name would be ignored and match every object.
    unknown = [key for key in query if key not in filterset_class.base_filters]
    if unknown:
        return _('Unknown filter: {names}.').format(names=', '.join(unknown))
    filterset = filterset_class(query, model.objects.all())
    if not filterset.is_valid():
        return '; '.join(f'{name}: {" ".join(errors)}' for name, errors in filterset.errors.items())
    return None


def filtered_objects(event):
    """The objects the event's filter matches (a queryset), or None."""
    if not event.filter_object_type_id:
        return None
    model = event.filter_object_type.model_class()
    filterset_class = filterset_for(model)
    if filterset_class is None:
        return None
    filterset = filterset_class(_query(event.filter_query), model.objects.all())
    return filterset.qs if filterset.is_valid() else model.objects.none()


#
# The scope roll-up: what an object sits in and what it is
#

def _with_ancestors(node):
    if node is None:
        return []
    try:
        return list(node.get_ancestors(include_self=True))
    except AttributeError:
        return [node]


def _site_scopes(site):
    if site is None:
        return []
    return [site] + _with_ancestors(site.region) + _with_ancestors(site.group)


def _vlan_scopes(obj):
    """The VLANs on the interfaces of device or VM `obj`, untagged or tagged."""
    from ipam.models import VLAN  # NetBox's own app: always installed.

    # Device and VM interfaces both hang off `interfaces`.
    interfaces = obj.interfaces.all()
    return list(VLAN.objects.filter(
        Q(pk__in=interfaces.values('untagged_vlan')) | Q(pk__in=interfaces.values('tagged_vlans'))
    ))


def _kind_scopes(obj):
    """What kind of device or VM `obj` is: role, platform (with their parents) and tenant."""
    return _with_ancestors(obj.role) + _with_ancestors(obj.platform) + [obj.tenant]


def scopes(obj):
    """
    `obj` and, with the scope_rollup setting, where it sits (site, region,
    site group, location, rack, cluster, host device) and what it is (role,
    type, manufacturer, platform, tenant, tags, VLANs). Components
    (interfaces, ports) take their device's.
    """
    if not get_setting('scope_rollup', True):
        return [obj]
    label = obj._meta.label_lower
    if label == 'dcim.device':
        around = (
            _site_scopes(obj.site) + _with_ancestors(obj.location) + [obj.rack, obj.cluster]
            + _kind_scopes(obj) + [obj.device_type, obj.device_type.manufacturer] + list(obj.tags.all())
            + _vlan_scopes(obj)
        )
    elif label == 'virtualization.virtualmachine':
        around = (
            _site_scopes(obj.site) + [obj.cluster, obj.device] + _kind_scopes(obj) + list(obj.tags.all())
            + _vlan_scopes(obj)
        )
    elif label == 'dcim.rack':
        around = _site_scopes(obj.site) + _with_ancestors(obj.location)
    elif label == 'dcim.location':
        around = _site_scopes(obj.site) + _with_ancestors(obj.parent)
    elif label == 'dcim.site':
        around = _site_scopes(obj)[1:]
    elif label in ('dcim.region', 'dcim.sitegroup', 'tenancy.tenantgroup'):
        around = _with_ancestors(obj)[:-1]
    elif _device_of(obj) is not None:
        # A component (interface, port, ...): its device and what is around it.
        return [obj] + scopes(obj.device)
    else:
        around = []
    return [obj] + [scope for scope in around if scope is not None]


def _tree(obj):
    """`obj` and everything under it (sub-regions, child locations, ...)."""
    try:
        return obj.get_descendants(include_self=True)
    except AttributeError:
        return [obj]


#: Criteria types, and how a link to each picks devices. The reverse of scopes().
DEVICE_MATCHES = {
    'dcim.devicerole': lambda obj: Q(role__in=_tree(obj)),
    'dcim.devicetype': lambda obj: Q(device_type=obj),
    'dcim.manufacturer': lambda obj: Q(device_type__manufacturer=obj),
    'dcim.platform': lambda obj: Q(platform__in=_tree(obj)),
    'dcim.site': lambda obj: Q(site=obj),
    'dcim.region': lambda obj: Q(site__region__in=_tree(obj)),
    'dcim.sitegroup': lambda obj: Q(site__group__in=_tree(obj)),
    'dcim.location': lambda obj: Q(location__in=_tree(obj)),
    'dcim.rack': lambda obj: Q(rack=obj),
    'virtualization.cluster': lambda obj: Q(cluster=obj),
    'tenancy.tenant': lambda obj: Q(tenant=obj),
    'extras.tag': lambda obj: Q(tags=obj),
    # A device is in a VLAN when one of its interfaces carries it, untagged or tagged.
    'ipam.vlan': lambda obj: Q(interfaces__untagged_vlan=obj) | Q(interfaces__tagged_vlans=obj),
}

#: Types whose links can be excluded.
EXCLUDABLE = frozenset(DEVICE_MATCHES) | frozenset(DEVICE_LABELS)


def _device_of(obj):
    """The device of a component (interface, port, ...), or None."""
    from dcim.models import Device  # NetBox's own app: always installed.

    device = getattr(obj, 'device', None) if hasattr(obj, 'device_id') else None
    return device if isinstance(device, Device) and obj._meta.label_lower not in DEVICE_LABELS else None


def _path_cables(cables):
    """
    The pks of `cables` (Cable objects or pks) and of every cable on a
    signal path through one of them. NetBox keeps a traced path (CablePath)
    from each endpoint (interface, console port, ...) through front and rear
    ports to the far end, so a cable between two patch panels shares its
    paths with the cables out to the devices on both sides.
    """
    from dcim.models import Cable, CablePath  # NetBox's own app: always installed.

    pks = {getattr(cable, 'pk', cable) for cable in cables}
    cable_type = ContentType.objects.get_for_model(Cable).pk
    # Path nodes are "<content type id>:<pk>" strings; _nodes is the flat list.
    nodes = [f'{cable_type}:{pk}' for pk in pks]
    for path_nodes in CablePath.objects.filter(_nodes__overlap=nodes).values_list('_nodes', flat=True):
        for node in path_nodes:
            type_id, _sep, pk = node.partition(':')
            if int(type_id) == cable_type:
                pks.add(int(pk))
    return pks


#: Pass-through ports: a signal path runs through them, they are not its ends.
PASS_THROUGH = frozenset(('dcim.frontport', 'dcim.rearport'))


def cable_endpoints(cables):
    """
    The device ports at the ends of the signal paths through `cables` (Cable
    objects or pks), as {(model, pk): cable pk}: the interface (or console,
    power port, ...) at each far end, with the picked cable that reaches it.
    NetBox traces a path (CablePath) from each endpoint through front and
    rear ports, so a cable between two patch panels reaches the ports
    patched in on both sides; the panels themselves are passed through.
    Circuit and power feed ends have no device and are left out.

    A cable on no path yet (say, between two panels with nothing patched
    in) counts its own ends instead, so it never affects nothing. Read as
    cabled now: re-cabling after the event was made changes the result.
    """
    from dcim.models import Cable, CablePath, CableTermination  # NetBox's own app: always installed.

    cable_type = ContentType.objects.get_for_model(Cable).pk
    found = {}
    for cable in cables:
        cable_pk = getattr(cable, 'pk', cable)
        # Path nodes are "<content type id>:<pk>" strings; path[0] holds the
        # origin ports and path[-1] the far end (several when the path splits).
        nodes = set()
        for path in CablePath.objects.filter(_nodes__overlap=[f'{cable_type}:{cable_pk}']).only('path'):
            if path.path:
                nodes.update(path.path[0])
                nodes.update(path.path[-1])
        ends = [tuple(int(part) for part in node.split(':')) for node in nodes]
        if not ends:
            ends = CableTermination.objects.filter(cable_id=cable_pk).values_list('termination_type', 'termination_id')
        for type_id, pk in ends:
            model = ContentType.objects.get_for_id(type_id).model_class()
            if model is None or (nodes and model._meta.label_lower in PASS_THROUGH):
                continue
            # Only device components: a circuit end or power feed has no device field.
            if any(field.name == 'device' and field.is_relation for field in model._meta.get_fields()):
                found.setdefault((model, pk), cable_pk)
    return found


def cable_devices(cables):
    """The pks of the devices owning a port in cable_endpoints(`cables`)."""
    by_model = {}
    for model, pk in cable_endpoints(cables):
        by_model.setdefault(model, []).append(pk)
    devices = set()
    for model, pks in by_model.items():
        devices.update(model.objects.filter(pk__in=pks).values_list('device', flat=True))
    return devices


def affected_interfaces(event, targets=None):
    """
    The interfaces at the ends of the event's picked cables, as a queryset
    of affected devices' interfaces (so exclusions apply), each annotated
    with `event_cable`: the pk of the picked cable that reaches it.
    """
    from django.db.models import Case, IntegerField, Value, When

    from dcim.models import Interface  # NetBox's own app: always installed.

    targets = targets or Targets(event)
    cables = _picked_cables(targets.picked) if targets.rollup else []
    ends = {pk: cable for (model, pk), cable in cable_endpoints(cables).items() if model is Interface}
    if not ends:
        return Interface.objects.none()
    return Interface.objects.filter(
        pk__in=ends, device__in=affected_devices(event, targets),
    ).annotate(event_cable=Case(
        *(When(pk=pk, then=Value(cable)) for pk, cable in ends.items()), output_field=IntegerField(),
    ))


def _picked_cables(objects):
    """The pks of the cables among `objects`."""
    return [obj.pk for obj in objects if obj._meta.label_lower == 'dcim.cable']


def _key(obj):
    return ContentType.objects.get_for_model(obj).pk, obj.pk


def _keys(objects):
    return {_key(obj) for obj in objects}


def scope_keys(obj):
    """The keys of `obj` and everything around it (scopes())."""
    return _keys(scopes(obj))


def load_links(owners):
    """
    Read the links of `owners` (events or rules) and the objects behind them
    in a few queries for all, instead of one per link. Components (interfaces,
    ports, disks) come with their device or VM, which the rule needs too.
    """
    owners = list(owners)
    prefetch_related_objects(owners, 'links__object_type', 'links__object')
    by_model = {}
    for owner in owners:
        for link in owner.links.all():
            if link.object is not None:
                by_model.setdefault(type(link.object), []).append(link.object)
    for objects in by_model.values():
        for field in ('device', 'virtual_machine'):
            if hasattr(objects[0], f'{field}_id'):
                prefetch_related_objects(objects, field)
    return owners


#
# An event's links, read as rules
#

class Targets:
    """
    An event's links sorted into the parts of the rule:

    - criteria: {label: [objects]} of criteria types, included;
    - picked: other included objects (devices, VMs, circuits, ...);
    - excluded: excluded objects;
    - deleted: links to objects deleted since (they count for nothing);
    - gone: criteria types whose every object was deleted. Such a kind
      still has to be met, and no device or VM can, so the criteria match
      nothing rather than dropping the kind and widening the event.
    """

    def __init__(self, event, objects=None, deleted=None):
        """
        `objects`: (object, excluded) pairs to read instead of the event's
        links, for an event not saved yet (the event form's preview), with
        `deleted` the links to deleted objects that saving keeps.
        """
        self.event = event
        self.rollup = get_setting('scope_rollup', True)
        self.criteria = OrderedDict()
        self.picked, self.excluded, self.deleted = [], [], list(deleted or [])
        if objects is None:
            objects = []
            loaded = 'links' in getattr(event, '_prefetched_objects_cache', {})
            for link in event.links.all() if loaded else event.links.select_related('object_type'):
                if link.object is None:
                    self.deleted.append(link)
                else:
                    objects.append((link.object, link.exclude))
        for obj, exclude in objects:
            if exclude:
                self.excluded.append(obj)
            elif obj._meta.label_lower in DEVICE_MATCHES and self.rollup:
                self.criteria.setdefault(obj._meta.label_lower, []).append(obj)
            else:
                self.picked.append(obj)
        self.gone = {
            f'{link.object_type.app_label}.{link.object_type.model}' for link in self.deleted
            if not link.exclude and self.rollup
        } & set(DEVICE_MATCHES) - set(self.criteria)
        self.included = [obj for objects in self.criteria.values() for obj in objects] + self.picked
        self.included_keys = _keys(self.included)
        self.excluded_keys = _keys(self.excluded)
        # With the roll-up, a picked component (interface, port, ...) takes in its
        # device or VM, as affected_devices() and affected_vms() count it.
        owners = [_device_of(obj) or _vm_of(obj) for obj in self.picked] if self.rollup else []
        self.owner_keys = _keys([owner for owner in owners if owner is not None])
        # A picked cable takes in the devices at the ends of its path, the same way.
        cables = _picked_cables(self.picked) if self.rollup else []
        if cables:
            from dcim.models import Device  # NetBox's own app: always installed.

            device_type = ContentType.objects.get_for_model(Device).pk
            self.owner_keys |= {(device_type, pk) for pk in cable_devices(cables)}

        # The filter: a criterion for devices or VMs, a list of objects otherwise.
        self.filter_model = event.filter_object_type.model_class() if event.filter_object_type_id else None
        self.filter_label = self.filter_model._meta.label_lower if self.filter_model else None
        self._filtered = None

    @property
    def filtered(self):
        """What the filter matches (a queryset), worked out once."""
        if self._filtered is None and self.filter_model is not None:
            self._filtered = filtered_objects(self.event)
        return self._filtered

    @property
    def filter_is_criterion(self):
        return self.filter_label in DEVICE_LABELS

    @property
    def has_criteria(self):
        return bool(self.criteria) or bool(self.gone) or self.filter_is_criterion

    def criteria_match(self, target, keys_of=scope_keys):
        """Whether a device or VM meets every criterion (and the device or VM filter). `keys_of`: see concerns()."""
        if not self.has_criteria or self.gone:
            return False
        if self.filter_is_criterion:
            if type(target) is not self.filter_model or not self.filtered.filter(pk=target.pk).exists():
                return False
        around = keys_of(target)
        return all(_keys(objects) & around for objects in self.criteria.values())

    def concerns(self, obj, keys_of=scope_keys):
        """
        Whether the event concerns `obj` (see the module docstring). `keys_of`
        gives an object's scope_keys(); a caller checking many events passes
        one that remembers them.
        """
        around = keys_of(obj)
        if around & self.excluded_keys:
            return False
        if _key(obj) in self.included_keys:
            return True
        target = _device_of(obj) if self.rollup else None
        target = target or obj
        if target._meta.label_lower in DEVICE_LABELS:
            # A device or VM (or a component of one): picked, or meeting the criteria.
            # The device or VM itself also when one of its components is picked.
            return _key(target) in self.included_keys or self.criteria_match(target, keys_of) \
                or (target is obj and _key(obj) in self.owner_keys)
        if self.filter_model is type(obj) and not self.filter_is_criterion:
            return self.filtered.filter(pk=obj.pk).exists()
        # A site, rack, ...: the event is about it or about where it sits.
        return bool(around & self.included_keys)


def concerns(event, obj):
    """Whether `event` concerns `obj`."""
    return Targets(event).concerns(obj)


#: How a criterion picks VMs, like DEVICE_MATCHES for devices. None: no VM
#: can match it (VMs have no device type, location or rack).
VM_MATCHES = {
    'dcim.devicerole': lambda obj: Q(role__in=_tree(obj)),
    'dcim.devicetype': None,
    'dcim.manufacturer': None,
    'dcim.platform': lambda obj: Q(platform__in=_tree(obj)),
    'dcim.site': lambda obj: Q(site=obj),
    'dcim.region': lambda obj: Q(site__region__in=_tree(obj)),
    'dcim.sitegroup': lambda obj: Q(site__group__in=_tree(obj)),
    'dcim.location': None,
    'dcim.rack': None,
    'virtualization.cluster': lambda obj: Q(cluster=obj),
    'tenancy.tenant': lambda obj: Q(tenant=obj),
    'extras.tag': lambda obj: Q(tags=obj),
    'ipam.vlan': lambda obj: Q(interfaces__untagged_vlan=obj) | Q(interfaces__tagged_vlans=obj),
}


def _vm_of(obj):
    """The VM of a VM interface or disk, or None."""
    from virtualization.models import VirtualMachine  # NetBox's own app: always installed.

    vm = getattr(obj, 'virtual_machine', None) if hasattr(obj, 'virtual_machine_id') else None
    return vm if isinstance(vm, VirtualMachine) else None


def _affected(model, matches, owner_of, targets):
    """
    Every `model` object (devices or VMs) the rule takes in: meeting all its
    criteria (`matches` turns one into a Q), picked one by one or through a
    component (`owner_of`), less excluded ones.
    """
    label = model._meta.label_lower
    condition = Q()

    # A device filter is a criterion no VM meets, and a VM filter one no device meets.
    other_filter = targets.filter_is_criterion and targets.filter_label != label
    if targets.has_criteria and not other_filter and not targets.gone:
        criteria = Q()
        for kind, objects in targets.criteria.items():
            if matches.get(kind) is None:
                criteria = None  # A kind this model can't have: nothing matches.
                break
            # Any of one kind ...
            any_of = Q()
            for obj in objects:
                any_of |= matches[kind](obj)
            # ... and each kind.
            criteria &= any_of
        if criteria is not None and targets.filter_label == label:
            criteria &= Q(pk__in=targets.filtered.values('pk'))
        if criteria is not None:
            condition |= criteria

    picked = set()
    for obj in targets.picked:
        if isinstance(obj, model):
            picked.add(obj.pk)
        elif targets.rollup and (owner := owner_of(obj)) is not None:
            # A picked component takes in its device (or VM), with the roll-up only.
            picked.add(owner.pk)
    if picked:
        condition |= Q(pk__in=picked)
    # A picked cable takes in the devices at the ends of its path (roll-up only; no VM has cables).
    cables = _picked_cables(targets.picked) if targets.rollup and label == 'dcim.device' else []
    if cables:
        condition |= Q(pk__in=cable_devices(cables))

    if not condition:
        return model.objects.none()

    # Excluded objects, and those under an excluded site, role, ...
    excluded = Q()
    for obj in targets.excluded:
        kind = obj._meta.label_lower
        if kind == label:
            excluded |= Q(pk=obj.pk)
        elif matches.get(kind) is not None and targets.rollup:
            excluded |= matches[kind](obj)
    found = model.objects.filter(condition)
    if excluded:
        found = found.exclude(excluded)
    return found.distinct()


def affected_devices(event, targets=None):
    """Every device the event concerns, as a queryset (see _affected())."""
    from dcim.models import Device  # NetBox's own app: always installed.

    return _affected(Device, DEVICE_MATCHES, _device_of, targets or Targets(event))


def affected_vms(event, targets=None):
    """Every VM the event concerns, as a queryset (see _affected())."""
    from virtualization.models import VirtualMachine  # NetBox's own app: always installed.

    return _affected(VirtualMachine, VM_MATCHES, _vm_of, targets or Targets(event))


def linked_objects(event, limit=100):
    """
    (objects, total): the included objects, then those a non-device filter
    matches, at most `limit`. Excluded links are left out. A link to a
    deleted object comes back as its EventObject (with object None).
    """
    found = list(event.links.filter(exclude=False).select_related('object_type'))
    seen = {(link.object_type_id, link.object_id) for link in found}
    found = [link.object if link.object is not None else link for link in found]
    total = len(found)
    matched = filtered_objects(event)
    if matched is not None and event.filter_object_type.model_class()._meta.label_lower not in DEVICE_LABELS:
        content_type = event.filter_object_type
        total += matched.count()
        for obj in matched[:max(limit - len(found), 0)]:
            if (content_type.pk, obj.pk) not in seen:
                found.append(obj)
    return found[:limit], total


def _names(objects, limit=10):
    names = [str(obj) for obj in objects[:limit]]
    if len(objects) > limit:
        names.append(_('{count} more').format(count=len(objects) - limit))
    return names


def hidden_links(links, user):
    """
    The pks of `links` (EventObject rows) whose object `user` may not view:
    shown without a name, as the name itself is what the user may not see.
    Links to deleted objects are not hidden (only their stored name is left).
    """
    links = list(links)
    # All objects at once: one query per type instead of one per link.
    prefetch_related_objects(links, 'object')
    links = [link for link in links if link.object is not None]
    allowed = {(type(obj), obj.pk) for obj in visible([link.object for link in links], user)}
    return {link.pk for link in links if (type(link.object), link.object.pk) not in allowed}


def visible(objects, user):
    """
    The objects of `objects` that `user` may view, in order. Objects of one
    type are checked with one query, against the user's object permissions.
    """
    if user is None or getattr(user, 'is_superuser', False):
        return list(objects)
    by_model = {}
    for obj in objects:
        by_model.setdefault(type(obj), []).append(obj.pk)
    allowed = set()
    for model, pks in by_model.items():
        queryset = model.objects.filter(pk__in=pks)
        if hasattr(queryset, 'restrict'):
            queryset = queryset.restrict(user, 'view')
        elif not user.has_perm(f'{model._meta.app_label}.view_{model._meta.model_name}'):
            continue
        allowed |= {(model, pk) for pk in queryset.values_list('pk', flat=True)}
    return [obj for obj in objects if (type(obj), obj.pk) in allowed]


def may_view_type(model, user):
    """Whether `user` may view any object of `model` at all."""
    if user is None or getattr(user, 'is_superuser', False):
        return True
    return user.has_perm(f'{model._meta.app_label}.view_{model._meta.model_name}')


def describe(event, targets=None, user=None):
    """
    The rule in words, for messages and calendar entries: "Device role:
    Access or Core, and Location: Floor 2. Also: sw-1. Except: Location: Lab".

    With `user`, only objects that user may view are named; the others are
    counted ("2 other objects"). Calendar feeds, synced calendars and
    e-mail are built per reader this way, like the event page.
    """
    targets = targets or Targets(event)
    hidden = 0

    def shown(objects):
        nonlocal hidden
        if user is None:
            return list(objects)
        found = visible(objects, user)
        hidden += len(objects) - len(found)
        return found

    parts = []
    criteria = []
    for objects in targets.criteria.values():
        names = shown(objects)
        if names:
            criteria.append(f'{type(names[0])._meta.verbose_name.capitalize()}: {_(" or ").join(_names(names))}')
    if event.filter_object_type_id:
        model = targets.filter_model
        if model is not None and may_view_type(model, user):
            criteria.append(_('{type} that match {filter}').format(
                type=model._meta.verbose_name_plural.capitalize(), filter=event.filter_query,
            ))
        else:
            # The filter itself can name objects (name=sw-1): left out with the type.
            hidden += 1
    if criteria:
        parts.append(_(', and ').join(criteria))
    picked = shown(targets.picked)
    if picked:
        label = _('Also') if criteria else _('Scope')
        parts.append(f'{label}: {", ".join(_names(picked))}')
    excluded = shown(targets.excluded)
    if excluded:
        text = ', '.join(f'{type(obj)._meta.verbose_name.capitalize()}: {obj}' for obj in excluded[:10])
        parts.append(_('Except: {objects}').format(objects=text))
    if hidden:
        parts.append(ngettext('{count} other object', '{count} other objects', hidden).format(count=hidden))
    return '. '.join(parts)


def _component_links_q(obj):
    """
    For a device or VM, with the roll-up: filter for events that pick one of
    its components (interfaces, ports, disks, ...), or for a device a cable
    on a path through it. Empty for anything else.
    """
    from dcim.models import Cable, CableTermination  # NetBox's own app: always installed.

    from .models import EventObject

    label = obj._meta.label_lower
    if label not in DEVICE_LABELS or not get_setting('scope_rollup', True):
        return Q()
    owner_field = 'device' if label == 'dcim.device' else 'virtual_machine'
    condition = Q()
    # Only the component types events link to at all: one query each.
    type_ids = EventObject.objects.filter(exclude=False).values_list('object_type', flat=True).distinct()
    for content_type in ContentType.objects.filter(pk__in=type_ids):
        model = content_type.model_class()
        if model is None or model._meta.label_lower in DEVICE_LABELS:
            continue
        if not any(field.name == owner_field and field.is_relation for field in model._meta.get_fields()):
            continue
        pks = model.objects.filter(**{owner_field: obj}).values('pk')
        condition |= Q(links__object_type=content_type, links__object_id__in=pks, links__exclude=False)
    if label == 'dcim.device':
        # Cables on a path through this device, as cabled now.
        own = CableTermination.objects.filter(_device=obj).values_list('cable', flat=True)
        cables = _path_cables(own)
        if cables:
            condition |= Q(
                links__object_type=ContentType.objects.get_for_model(Cable),
                links__object_id__in=cables, links__exclude=False,
            )
    return condition


def events_for_object(obj, queryset):
    """The events of `queryset` that concern `obj` (see Targets.concerns())."""
    # Candidates: events that include `obj` or something around it, or whose
    # filter is of its type. Each is then checked against the whole rule.
    condition = Q()
    for scope in scopes(obj):
        content_type = ContentType.objects.get_for_model(scope)
        condition |= Q(links__object_type=content_type, links__object_id=scope.pk, links__exclude=False)
    content_type = ContentType.objects.get_for_model(_device_of(obj) or obj)
    condition |= Q(filter_object_type=content_type)
    condition |= _component_links_q(obj)
    candidates = Event.objects.filter(condition, pk__in=queryset.order_by().values('pk'))
    candidates = load_links(candidates.distinct().select_related('filter_object_type'))
    known = {}

    def keys_of(target):
        # The object's surroundings are the same for every event: read them once.
        key = _key(target)
        if key not in known:
            known[key] = scope_keys(target)
        return known[key]

    matched = [event.pk for event in candidates if Targets(event).concerns(obj, keys_of)]
    return queryset.filter(pk__in=matched)


#
# Where an event happens (Event.regions, site_groups, sites, locations).
# Apart from the targeting rule above: a place never adds devices or objects.
#

def where_q(obj):
    """
    Filter for the events that happen at `obj` (a region, site group, site
    or location): where it, something around it or something inside it is
    set. So an event at a region shows on its sites, and an event at a site
    on its region. Other objects match nothing.
    """
    from dcim.models import Location, Region, Site, SiteGroup  # NetBox's own app: always installed.

    def at_site(site):
        # The site itself, and the regions and site groups around it.
        return (
            Q(sites=site) | Q(regions__in=_with_ancestors(site.region))
            | Q(site_groups__in=_with_ancestors(site.group))
        )

    if isinstance(obj, Region):
        inside = _tree(obj)
        return (
            Q(regions__in=_with_ancestors(obj)) | Q(regions__in=inside)
            | Q(sites__region__in=inside) | Q(locations__site__region__in=inside)
        )
    if isinstance(obj, SiteGroup):
        inside = _tree(obj)
        return (
            Q(site_groups__in=_with_ancestors(obj)) | Q(site_groups__in=inside)
            | Q(sites__group__in=inside) | Q(locations__site__group__in=inside)
        )
    if isinstance(obj, Site):
        return at_site(obj) | Q(locations__site=obj)
    if isinstance(obj, Location):
        return at_site(obj.site) | Q(locations__in=_with_ancestors(obj)) | Q(locations__in=_tree(obj))
    return Q(pk__in=[])


def events_at(obj, queryset):
    """The events of `queryset` that happen at `obj` (see where_q())."""
    return queryset.filter(where_q(obj)).distinct()
