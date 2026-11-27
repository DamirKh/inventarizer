"""pycomm3 transport for a single chassis.

Only the two CIP requests needed to enumerate a backplane are implemented:
the Identity Object (class 1) and the backplane object (class 0x66). ControlNet
and nested chassis traversal will be added in a later milestone.

pycomm3 is imported at module import time, so this module must only be imported
by code that actually scans (see ``irt.__main__.cmd_scan``).
"""

from __future__ import annotations

import contextlib
import logging

from pycomm3 import (
    SHORT_STRING,
    UDINT,
    UINT,
    USINT,
    CIPDriver,
    Services,
    Struct,
    n_bytes,
)
from pycomm3.exceptions import CommError, RequestError, ResponseError

from irt.scan.base import BackplaneInfo, ChassisTransport, ModuleInfo

log = logging.getLogger(__name__)

# Identity Object, Get Attributes All. Unconnected send is tried first because
# some old adapters reject connected explicit messaging.
WHO = {
    "service": Services.get_attributes_all,
    "class_code": 0x01,
    "instance": 0x01,
    "connected": False,
    "unconnected_send": True,
    "route_path": True,
    "name": "who",
}
WHO_CONNECTED = {**WHO, "connected": True, "unconnected_send": False}

BACKPLANE = {
    "service": Services.get_attributes_all,
    "class_code": 0x66,
    "instance": 0x01,
    "attribute": 0x00,
    "connected": False,
    "unconnected_send": True,
    "route_path": True,
    "name": "backplane",
}
BACKPLANE_CONNECTED = {**BACKPLANE, "connected": True, "unconnected_send": False}

IDENTITY = Struct(
    UINT("vendor"),
    UINT("product_type"),
    UINT("product_code"),
    USINT("major"),
    USINT("minor"),
    n_bytes(2, "status"),
    UDINT("serial_no"),
    SHORT_STRING("product_name"),
)

BACKPLANE_IDENTITY = Struct(
    USINT("rx_bad_m_crc_ctr"),
    USINT("multicast_crc_error_threshold"),
    USINT("rx_bad_crc_ctr"),
    USINT("rx_bus_timeout_ctr"),
    USINT("tx_bad_crc_ctr"),
    USINT("tx_bus_timeout_ctr"),
    USINT("tx_retry_limit"),
    USINT("bp_status"),
    UINT("mod_addr"),
    USINT("major_rev"),
    USINT("minor_rev"),
    UDINT("serial_no"),
    UINT("size"),
)


class Pycomm3Transport(ChassisTransport):
    """CIP operations against real hardware, one driver per request."""

    def identity(self, path: str) -> ModuleInfo | None:
        response = self._request(path, WHO, WHO_CONNECTED)
        if response is None:
            return None
        try:
            data = IDENTITY.decode(response.value)
        except Exception:
            log.debug("cannot decode identity at %s", path, exc_info=True)
            return None
        return ModuleInfo(
            vendor=data["vendor"],
            product_type=data["product_type"],
            product_code=data["product_code"],
            major=data["major"],
            minor=data["minor"],
            status=bytes(data["status"]).hex(),
            serial=f"{data['serial_no']:08x}",
            product_name=str(data["product_name"]),
        )

    def backplane(self, path: str) -> BackplaneInfo | None:
        response = self._request(path, BACKPLANE, BACKPLANE_CONNECTED)
        if response is None:
            return None
        try:
            data = BACKPLANE_IDENTITY.decode(response.value)
        except Exception:
            log.debug("cannot decode backplane at %s", path, exc_info=True)
            return None
        size = data.get("size") or None
        return BackplaneInfo(
            size=size,
            serial=f"{data['serial_no']:08x}",
            entry_module_slot=data.get("mod_addr"),
            major_rev=data.get("major_rev"),
            minor_rev=data.get("minor_rev"),
            status=bytes(data.get("bp_status", b"")).hex() or None,
        )

    @staticmethod
    def _request(path: str, *variants: dict):
        driver = CIPDriver(path)
        try:
            driver.open()
        except (CommError, OSError):
            log.debug("cannot open %s", path, exc_info=True)
            return None
        try:
            for request in variants:
                response = driver.generic_message(**request)
                if response is not None and not response.error:
                    return response
            return None
        except (CommError, ResponseError, RequestError, OSError, ValueError):
            log.debug("request failed at %s", path, exc_info=True)
            return None
        finally:
            with contextlib.suppress(Exception):
                driver.close()


__all__ = ["Pycomm3Transport"]
