"""Support for SmartThings Cloud."""

import asyncio
from collections.abc import Callable
import contextlib
from copy import deepcopy
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any, cast

from pysmartthings import (
    Attribute,
    Capability,
    Category,
    ComponentStatus,
    Device,
    DeviceEvent,
    DeviceHealthEvent,
    Lifecycle,
    Scene,
    SmartThings,
    SmartThingsAuthenticationFailedError,
    SmartThingsConnectionError,
    SmartThingsError,
    SmartThingsSinkError,
    Status,
)
from pysmartthings.models import HealthStatus

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_CONNECTIONS,
    ATTR_HW_VERSION,
    ATTR_MANUFACTURER,
    ATTR_MODEL,
    ATTR_MODEL_ID,
    ATTR_SERIAL_NUMBER,
    ATTR_SUGGESTED_AREA,
    ATTR_SW_VERSION,
    ATTR_VIA_DEVICE,
    CONF_ACCESS_TOKEN,
    CONF_TOKEN,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    OAuth2TokenRequestError,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    ImplementationUnavailableError,
    OAuth2Session,
    async_get_config_entry_implementation,
)
from homeassistant.helpers.entity_registry import RegistryEntry, async_migrate_entries

from .const import (
    BINARY_SENSOR_ATTRIBUTES_TO_CAPABILITIES,
    CONF_INSTALLED_APP_ID,
    CONF_LOCATION_ID,
    CONF_SUBSCRIPTION_ID,
    DOMAIN,
    EVENT_BUTTON,
    MAIN,
    OLD_DATA,
    POLL_INTERVAL,
    SENSOR_ATTRIBUTES_TO_CAPABILITIES,
)

_LOGGER = logging.getLogger(__name__)


def format_zigbee_address(address: str) -> str:
    """Format a zigbee address to be more readable."""
    return ":".join(address.lower()[i : i + 2] for i in range(0, 16, 2))


@dataclass
class SmartThingsData:
    """Define an object to hold SmartThings data."""

    devices: dict[str, FullDevice]
    scenes: dict[str, Scene]
    rooms: dict[str, str]
    client: SmartThings


@dataclass
class FullDevice:
    """Define an object to hold device data."""

    device: Device
    status: dict[str, ComponentStatus]
    online: bool


type SmartThingsConfigEntry = ConfigEntry[SmartThingsData]

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.EVENT,
    Platform.FAN,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SCENE,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
    Platform.UPDATE,
    Platform.VACUUM,
    Platform.VALVE,
    Platform.WATER_HEATER,
]


async def async_setup_entry(hass: HomeAssistant, entry: SmartThingsConfigEntry) -> bool:
    """Initialize config entry which represents an installed SmartApp."""
    # The oauth smartthings entry will have a token, older ones are version 3
    # after migration but still require reauthentication
    if CONF_TOKEN not in entry.data:
        raise ConfigEntryAuthFailed("Config entry missing token")
    try:
        implementation = await async_get_config_entry_implementation(hass, entry)
    except ImplementationUnavailableError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="oauth2_implementation_unavailable",
        ) from err
    session = OAuth2Session(hass, entry, implementation)

    try:
        await session.async_ensure_token_valid()
    except OAuth2TokenRequestReauthError as err:
        raise ConfigEntryAuthFailed from err
    except OAuth2TokenRequestError as err:
        raise ConfigEntryNotReady from err

    client = SmartThings(session=async_get_clientsession(hass))

    async def _refresh_token() -> str:
        await session.async_ensure_token_valid()
        token = session.token[CONF_ACCESS_TOKEN]
        if TYPE_CHECKING:
            assert isinstance(token, str)
        return token

    client.refresh_token_function = _refresh_token

    # NOTE: This fork replaces the upstream SSE push subscription (which needs
    # the Samsung partner-only "sse" scope, held by Nabu Casa) with REST
    # polling. No create_subscription / subscribe / delete_subscription calls
    # are made here; the poll loop is started after runtime_data is set up.

    device_status: dict[str, FullDevice] = {}
    try:
        rooms = {
            room.room_id: room.name
            for room in await client.get_rooms(location_id=entry.data[CONF_LOCATION_ID])
        }
        devices = await client.get_devices()
        for device in devices:
            if (
                (main_component := device.components.get(MAIN)) is not None
                and main_component.manufacturer_category is Category.BLUETOOTH_TRACKER
            ):
                device_status[device.device_id] = FullDevice(
                    device=device,
                    status={},
                    online=True,
                )
                continue
            status = process_status(await client.get_device_status(device.device_id))
            online = await client.get_device_health(device.device_id)
            device_status[device.device_id] = FullDevice(
                device=device, status=status, online=online.state == HealthStatus.ONLINE
            )
    except SmartThingsAuthenticationFailedError as err:
        raise ConfigEntryAuthFailed from err

    device_registry = dr.async_get(hass)
    create_devices(device_registry, device_status, entry, rooms)

    scenes = {
        scene.scene_id: scene
        for scene in await client.get_scenes(location_id=entry.data[CONF_LOCATION_ID])
    }

    def handle_deleted_device(device_id: str) -> None:
        """Handle a deleted device."""
        dev_entry = device_registry.async_get_device(
            identifiers={(DOMAIN, device_id)},
        )
        if dev_entry is not None:
            device_registry.async_update_device(
                dev_entry.id, remove_config_entry_id=entry.entry_id
            )

    entry.async_on_unload(
        client.add_device_lifecycle_event_listener(
            Lifecycle.DELETE, handle_deleted_device
        )
    )

    entry.runtime_data = SmartThingsData(
        devices={
            device_id: device
            for device_id, device in device_status.items()
            if MAIN in device.status
        },
        client=client,
        scenes=scenes,
        rooms=rooms,
    )

    # Events are deprecated and will be removed in 2025.10
    def handle_button_press(event: DeviceEvent) -> None:
        """Handle a button press."""
        if (
            event.capability is Capability.BUTTON
            and event.attribute is Attribute.BUTTON
        ):
            hass.bus.async_fire(
                EVENT_BUTTON,
                {
                    "component_id": event.component_id,
                    "device_id": event.device_id,
                    "location_id": event.location_id,
                    "value": event.value,
                    "name": entry.runtime_data.devices[event.device_id].device.label,
                    "data": event.data,
                },
            )

    entry.async_on_unload(
        client.add_unspecified_device_event_listener(handle_button_press)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Start REST polling (replaces the upstream SSE socket). Created as an
    # entry background task so it is cancelled automatically on unload.
    entry.async_create_background_task(
        hass,
        _poll_loop(hass, entry, client),
        "smartthings_poll",
    )

    device_entries = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    for device_entry in device_entries:
        device_id = next(
            identifier[1]
            for identifier in device_entry.identifiers
            if identifier[0] == DOMAIN
        )
        if any(
            device_id.startswith(device_identifier)
            for device_identifier in device_status
        ):
            continue
        device_registry.async_update_device(
            device_entry.id, remove_config_entry_id=entry.entry_id
        )

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: SmartThingsConfigEntry
) -> bool:
    """Unload a config entry."""
    # The poll loop is an entry background task and is cancelled automatically.
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _dispatch_capability_event(client: SmartThings, event: DeviceEvent) -> None:
    """Feed a synthesized capability event to the client's listeners.

    Mirrors ``pysmartthings.SmartThings._dispatch_event`` (DEVICE_EVENT branch).
    pysmartthings only exposes listener *registration*, not emission, so we
    reach the name-mangled registries directly. This couples to pysmartthings
    internals (pinned in manifest requirements); see README.
    """
    unspecified = getattr(
        client, "_SmartThings__unspecified_device_event_listeners", []
    )
    device_listeners = getattr(client, "_SmartThings__device_event_listeners", {})
    capability_listeners = getattr(
        client, "_SmartThings__capability_event_listeners", {}
    )
    for callback in list(unspecified):
        callback(event)
    for callback in list(device_listeners.get(event.device_id, [])):
        callback(event)
    key = (event.device_id, event.component_id, event.capability)
    for callback in list(capability_listeners.get(key, [])):
        callback(event)


def _dispatch_health_event(client: SmartThings, event: DeviceHealthEvent) -> None:
    """Feed a synthesized availability event to the client's listeners."""
    availability_listeners = getattr(
        client, "_SmartThings__device_availability_event_listeners", {}
    )
    for callback in list(availability_listeners.get(event.device_id, [])):
        callback(event)


async def _poll_loop(
    hass: HomeAssistant, entry: SmartThingsConfigEntry, client: SmartThings
) -> None:
    """Poll device status on an interval and dispatch changes as events.

    This replaces the upstream SSE push subscription. For each device we fetch
    status + health, update the in-place ``Status`` objects the entities hold a
    reference to, and re-fire the same capability/availability listeners the
    entities registered — so no entity platform needs to change.
    """
    location_id = entry.data[CONF_LOCATION_ID]
    while True:
        await asyncio.sleep(POLL_INTERVAL)
        data = entry.runtime_data
        for device_id, full in list(data.devices.items()):
            try:
                new_status = process_status(
                    await client.get_device_status(device_id)
                )
            except SmartThingsAuthenticationFailedError:
                entry.async_start_reauth(hass)
                return
            except SmartThingsError as err:
                _LOGGER.debug("Poll status failed for %s: %s", device_id, err)
            else:
                for component_id, capabilities in new_status.items():
                    old_component = full.status.setdefault(component_id, {})
                    for capability, attributes in capabilities.items():
                        old_capability = old_component.setdefault(capability, {})
                        for attribute, new_st in attributes.items():
                            old_st = old_capability.get(attribute)
                            changed = (
                                old_st is None
                                or old_st.value != new_st.value
                                or old_st.data != new_st.data
                            )
                            if old_st is None:
                                old_capability[attribute] = new_st
                            else:
                                old_st.value = new_st.value
                                old_st.unit = new_st.unit
                                old_st.data = new_st.data
                                old_st.timestamp = new_st.timestamp
                            if changed:
                                _dispatch_capability_event(
                                    client,
                                    DeviceEvent(
                                        event_id="",
                                        location_id=location_id,
                                        owner_id="",
                                        device_id=device_id,
                                        component_id=component_id,
                                        capability=capability,
                                        attribute=attribute,
                                        value=new_st.value,
                                        data=new_st.data,
                                    ),
                                )
            try:
                health = await client.get_device_health(device_id)
            except SmartThingsError as err:
                _LOGGER.debug("Poll health failed for %s: %s", device_id, err)
            else:
                online = health.state == HealthStatus.ONLINE
                if online != full.online:
                    full.online = online
                    _dispatch_health_event(
                        client,
                        DeviceHealthEvent(
                            device_id=device_id,
                            location_id=location_id,
                            status=health.state,
                        ),
                    )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Handle config entry migration."""

    if entry.version < 3:
        # We keep the old data around, so we can use that
        # to clean up the webhook in the future
        hass.config_entries.async_update_entry(
            entry, version=3, data={OLD_DATA: dict(entry.data)}
        )

    if entry.minor_version < 2:

        def migrate_entities(entity_entry: RegistryEntry) -> dict[str, Any] | None:
            if entity_entry.domain == "binary_sensor":
                device_id, attribute = entity_entry.unique_id.split(".")
                if (
                    capability := BINARY_SENSOR_ATTRIBUTES_TO_CAPABILITIES.get(
                        attribute
                    )
                ) is None:
                    return None
                new_unique_id = (
                    f"{device_id}_{MAIN}_{capability}_{attribute}_{attribute}"
                )
                return {
                    "new_unique_id": new_unique_id,
                }
            if entity_entry.domain in {"cover", "climate", "fan", "light", "lock"}:
                return {"new_unique_id": f"{entity_entry.unique_id}_{MAIN}"}
            if entity_entry.domain == "sensor":
                delimiter = "." if " " not in entity_entry.unique_id else " "
                if delimiter not in entity_entry.unique_id:
                    return None
                device_id, attribute = entity_entry.unique_id.split(
                    delimiter, maxsplit=1
                )
                if (
                    capability := SENSOR_ATTRIBUTES_TO_CAPABILITIES.get(attribute)
                ) is None:
                    if attribute in {
                        "energy_meter",
                        "power_meter",
                        "deltaEnergy_meter",
                        "powerEnergy_meter",
                        "energySaved_meter",
                    }:
                        return {
                            "new_unique_id": (
                                f"{device_id}_{MAIN}"
                                f"_{Capability.POWER_CONSUMPTION_REPORT}"
                                f"_{Attribute.POWER_CONSUMPTION}"
                                f"_{attribute}"
                            ),
                        }
                    if attribute in {
                        "X Coordinate",
                        "Y Coordinate",
                        "Z Coordinate",
                    }:
                        new_attribute = {
                            "X Coordinate": "x_coordinate",
                            "Y Coordinate": "y_coordinate",
                            "Z Coordinate": "z_coordinate",
                        }[attribute]
                        return {
                            "new_unique_id": (
                                f"{device_id}_{MAIN}"
                                f"_{Capability.THREE_AXIS}"
                                f"_{Attribute.THREE_AXIS}"
                                f"_{new_attribute}"
                            ),
                        }
                    if attribute in {
                        Attribute.MACHINE_STATE,
                        Attribute.COMPLETION_TIME,
                    }:
                        capability = determine_machine_type(
                            hass, entry.entry_id, device_id
                        )
                        if capability is None:
                            return None
                        return {
                            "new_unique_id": (
                                f"{device_id}_{MAIN}"
                                f"_{capability}"
                                f"_{attribute}_{attribute}"
                            ),
                        }
                    return None
                return {
                    "new_unique_id": (
                        f"{device_id}_{MAIN}_{capability}_{attribute}_{attribute}"
                    ),
                }

            if entity_entry.domain == "switch":
                return {
                    "new_unique_id": (
                        f"{entity_entry.unique_id}_{MAIN}"
                        f"_{Capability.SWITCH}"
                        f"_{Attribute.SWITCH}"
                        f"_{Attribute.SWITCH}"
                    ),
                }

            return None

        await async_migrate_entries(hass, entry.entry_id, migrate_entities)
        hass.config_entries.async_update_entry(
            entry,
            minor_version=2,
        )

    if entry.minor_version < 3:
        data = deepcopy(dict(entry.data))
        old_data: dict[str, Any] | None = data.pop(OLD_DATA, None)
        if old_data is not None:
            _LOGGER.info("Found old data during migration")
            client = SmartThings(session=async_get_clientsession(hass))
            access_token = old_data[CONF_ACCESS_TOKEN]
            installed_app_id = old_data[CONF_INSTALLED_APP_ID]
            try:
                app = await client.get_installed_app(access_token, installed_app_id)
                _LOGGER.info("Found old app %s, named %s", app.app_id, app.display_name)
                await client.delete_installed_app(access_token, installed_app_id)
                await client.delete_smart_app(access_token, app.app_id)
            except SmartThingsError as err:
                _LOGGER.warning(
                    "Could not clean up old smart app during migration: %s", err
                )
            else:
                _LOGGER.info("Successfully cleaned up old smart app during migration")
            if CONF_TOKEN not in data:
                data[OLD_DATA] = {CONF_LOCATION_ID: old_data[CONF_LOCATION_ID]}
        hass.config_entries.async_update_entry(
            entry,
            data=data,
            minor_version=3,
        )

    return True


def determine_machine_type(
    hass: HomeAssistant,
    entry_id: str,
    device_id: str,
) -> Capability | None:
    """Determine the machine type for a device."""
    entity_registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(entity_registry, entry_id)
    device_entries = [entry for entry in entries if device_id in entry.unique_id]
    for entry in device_entries:
        if Attribute.DISHWASHER_JOB_STATE in entry.unique_id:
            return Capability.DISHWASHER_OPERATING_STATE
        if Attribute.WASHER_JOB_STATE in entry.unique_id:
            return Capability.WASHER_OPERATING_STATE
        if Attribute.DRYER_JOB_STATE in entry.unique_id:
            return Capability.DRYER_OPERATING_STATE
        if Attribute.OVEN_JOB_STATE in entry.unique_id:
            return Capability.OVEN_OPERATING_STATE
    return None


def create_devices(
    device_registry: dr.DeviceRegistry,
    devices: dict[str, FullDevice],
    entry: SmartThingsConfigEntry,
    rooms: dict[str, str],
) -> None:
    """Create devices in the device registry."""
    for device in sorted(
        devices.values(), key=lambda d: d.device.parent_device_id or ""
    ):
        kwargs: dict[str, Any] = {}
        if device.device.hub is not None:
            kwargs = {
                ATTR_SW_VERSION: device.device.hub.firmware_version,
                ATTR_MODEL: device.device.hub.hardware_type,
            }
            if device.device.hub.mac_address:
                kwargs[ATTR_CONNECTIONS] = {
                    (dr.CONNECTION_NETWORK_MAC, device.device.hub.mac_address)
                }
            if device.device.hub.hub_eui:
                connections = kwargs.setdefault(ATTR_CONNECTIONS, set())
                connections.add(
                    (
                        dr.CONNECTION_ZIGBEE,
                        format_zigbee_address(device.device.hub.hub_eui),
                    )
                )
        if device.device.parent_device_id and device.device.parent_device_id in devices:
            kwargs[ATTR_VIA_DEVICE] = (DOMAIN, device.device.parent_device_id)
        if (ocf := device.device.ocf) is not None:
            kwargs.update(
                {
                    ATTR_MANUFACTURER: ocf.manufacturer_name,
                    ATTR_MODEL_ID: ocf.model_code,
                    ATTR_MODEL: (
                        (ocf.model_number.split("|")[0]) if ocf.model_number else None
                    ),
                    ATTR_HW_VERSION: ocf.hardware_version,
                    ATTR_SW_VERSION: ocf.firmware_version,
                }
            )
        if (viper := device.device.viper) is not None:
            kwargs.update(
                {
                    ATTR_MANUFACTURER: viper.manufacturer_name,
                    ATTR_MODEL: viper.model_name,
                    ATTR_HW_VERSION: viper.hardware_version,
                    ATTR_SW_VERSION: viper.software_version,
                }
            )
        if (zigbee := device.device.zigbee) is not None:
            kwargs[ATTR_CONNECTIONS] = {
                (dr.CONNECTION_ZIGBEE, format_zigbee_address(zigbee.eui))
            }
        if (matter := device.device.matter) is not None:
            kwargs.update(
                {
                    ATTR_HW_VERSION: matter.hardware_version,
                    ATTR_SW_VERSION: matter.software_version,
                    ATTR_SERIAL_NUMBER: matter.serial_number,
                }
            )
        if (main_component := device.status.get(MAIN)) is not None:
            if (
                device_identification := main_component.get(
                    Capability.SAMSUNG_CE_DEVICE_IDENTIFICATION
                )
            ) is not None:
                new_kwargs = {
                    ATTR_SERIAL_NUMBER: device_identification[
                        Attribute.SERIAL_NUMBER
                    ].value
                }
                if ATTR_MODEL_ID not in kwargs:
                    new_kwargs[ATTR_MODEL_ID] = device_identification[
                        Attribute.MODEL_NAME
                    ].value
                kwargs.update(new_kwargs)
            if (
                device_status := main_component.get(Capability.SAMSUNG_IM_DEVICESTATUS)
            ) is not None:
                mac_connections: set[tuple[str, str]] = set()
                status = cast(dict[str, str], device_status[Attribute.STATUS].value)
                if wifi_mac := status.get("wifiMac"):
                    mac_connections.add((dr.CONNECTION_NETWORK_MAC, wifi_mac))
                if bluetooth_address := status.get("btAddr"):
                    mac_connections.add(
                        (dr.CONNECTION_BLUETOOTH, bluetooth_address.lower())
                    )
                if mac_connections:
                    kwargs.setdefault(ATTR_CONNECTIONS, set()).update(mac_connections)
        if (
            device_registry.async_get_device({(DOMAIN, device.device.device_id)})
            is None
        ):
            kwargs.update(
                {
                    ATTR_SUGGESTED_AREA: (
                        rooms.get(device.device.room_id)
                        if device.device.room_id
                        else None
                    )
                }
            )
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, device.device.device_id)},
            configuration_url="https://account.smartthings.com",
            name=device.device.label,
            **kwargs,
        )


KEEP_CAPABILITY_QUIRK: dict[
    Capability | str, Callable[[dict[Attribute | str, Status]], bool]
] = {
    Capability.DRYER_OPERATING_STATE: (
        lambda status: status[Attribute.SUPPORTED_MACHINE_STATES].value is not None
    ),
    Capability.WASHER_OPERATING_STATE: (
        lambda status: status[Attribute.SUPPORTED_MACHINE_STATES].value is not None
    ),
    Capability.DEMAND_RESPONSE_LOAD_CONTROL: lambda _: True,
    Capability.SAMSUNG_CE_AIR_CONDITIONER_LIGHTING: (
        lambda status: status[Attribute.LIGHTING].value is not None
    ),
    Capability.SAMSUNG_CE_AIR_CONDITIONER_BEEP: (
        lambda status: status[Attribute.BEEP].value is not None
    ),
}


def process_status(status: dict[str, ComponentStatus]) -> dict[str, ComponentStatus]:
    """Remove disabled capabilities from status."""
    if (main_component := status.get(MAIN)) is None:
        return status
    if (
        disabled_components_capability := main_component.get(
            Capability.CUSTOM_DISABLED_COMPONENTS
        )
    ) is not None:
        disabled_components = cast(
            list[str],
            disabled_components_capability[Attribute.DISABLED_COMPONENTS].value,
        )
        if disabled_components is not None:
            for component in disabled_components:
                # Burner components are named burner-06
                # but disabledComponents contain burner-6
                if "burner" in component:
                    burner_id = int(component.split("-")[-1])
                    component = f"burner-0{burner_id}"
                # Don't delete 'lamp' component even when disabled
                if component in status and component != "lamp":
                    del status[component]
    for component_status in status.values():
        process_component_status(component_status)
    return status


def process_component_status(status: ComponentStatus) -> None:
    """Remove disabled capabilities from component status."""
    if (
        disabled_capabilities_capability := status.get(
            Capability.CUSTOM_DISABLED_CAPABILITIES
        )
    ) is not None:
        disabled_capabilities = cast(
            list[Capability | str],
            disabled_capabilities_capability[Attribute.DISABLED_CAPABILITIES].value,
        )
        if disabled_capabilities is not None:
            for capability in disabled_capabilities:
                if capability in status and (
                    capability not in KEEP_CAPABILITY_QUIRK
                    or not KEEP_CAPABILITY_QUIRK[capability](status[capability])
                ):
                    del status[capability]
