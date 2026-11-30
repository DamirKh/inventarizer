"""pycomm3 transport for a whole CIP tree from one entry point.

Unlike the first scanner version, this transport keeps a single EtherNet/IP
session per system and sends UCMM ``Unconnected Send`` requests with an
explicit route path, the way RSLinx/RSLogix browse a network:

    route ()                    entry point itself
    route ((1, 3),)            backplane slot 3
    route ((1, 2), (2, 13))    ControlNet node 13 behind slot 2
    route ((1, 2), (2, 13), (1, 0))  slot 0 of that remote chassis

pycomm3 is imported at module import time, so only the scan layer imports this
module.
"""

from __future__ import annotations

import logging
import time

from pycomm3 import (
    SHORT_STRING,
    STRING,
    UDINT,
    UINT,
    USINT,
    CIPDriver,
    Services,
    Struct,
    n_bytes,
)
from pycomm3.exceptions import CommError, RequestError, ResponseError

from irt.scan.base import (
    BackplaneInfo,
    ChassisTransport,
    ModuleInfo,
    Route,
    route_text,
)

log = logging.getLogger(__name__)

WHO = {
    "service": Services.get_attributes_all,
    "class_code": 0x01,
    "instance": 0x01,
    "name": "who",
}

BACKPLANE = {
    "service": Services.get_attributes_all,
    "class_code": 0x66,
    "instance": 0x01,
    "attribute": 0x00,
    "name": "backplane",
}

FLEX_MODULES = {
    "service": Services.get_attributes_all,
    "class_code": 0x78,
    "instance": 0x01,
    "name": "flex_modules",
}

MODULE_NAME = {
    "service": Services.get_attributes_all,
    "class_code": 0x64,
    "instance": 0x01,
    "name": "module_name",
}

PROGRAM_NAME = {
    "service": Services.get_attribute_single,
    "class_code": 0x37,
    "instance": 0xC8,
    "attribute": 0x04,
    "name": "program_name",
}

CN_NODE = {
    "service": Services.get_attribute_single,
    "class_code": 0xF0,
    "instance": 0x01,
    "attribute": 0x84,
    "name": "cn_node",
}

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
    """One ENIP session, one route-based request at a time."""

    def __init__(
        self,
        entry_point: str,
        *,
        socket_timeout: float = 5.0,
        retries: int = 2,
    ) -> None:
        self.entry_point = entry_point
        self.socket_timeout = socket_timeout
        self.retries = max(1, retries)
        self._driver: CIPDriver | None = None

    # -- session ------------------------------------------------------------
    def _open(self) -> None:
        if self._driver is not None:
            return
        driver = CIPDriver(self.entry_point, socket_timeout=self.socket_timeout)
        if not driver.open():
            raise CommError(f"cannot open {self.entry_point}")
        self._driver = driver

    def close(self) -> None:
        driver, self._driver = self._driver, None
        if driver is not None:
            try:
                driver.close()
            except Exception:  # pragma: no cover - best effort on teardown
                log.debug("cannot close %s", self.entry_point, exc_info=True)

    def __enter__(self) -> Pycomm3Transport:
        self._open()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- requests -----------------------------------------------------------
    def _request(self, route: Route, request: dict):
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                self._open()
                assert self._driver is not None
                path = route_text(route)
                response = self._driver.generic_message(
                    connected=False,
                    unconnected_send=bool(path),
                    route_path=path or False,
                    **request,
                )
                if response is not None and not response.error:
                    return response
                return None
            except (CommError, ResponseError, RequestError, OSError, ValueError) as exc:
                last_error = exc
                self.close()
                if attempt < self.retries:
                    time.sleep(0.05 * (attempt + 1))
        if last_error is not None:
            log.debug("request failed at %s", route_text(route), exc_info=last_error)
        return None

    # -- CIP objects --------------------------------------------------------
    def identity(self, route: Route) -> ModuleInfo | None:
        response = self._request(route, WHO)
        if response is None:
            return None
        try:
            data = IDENTITY.decode(response.value)
        except Exception:
            log.debug("cannot decode identity at %s", route_text(route), exc_info=True)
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

    def backplane(self, route: Route) -> BackplaneInfo | None:
        response = self._request(route, BACKPLANE)
        if response is None:
            return None
        try:
            data = BACKPLANE_IDENTITY.decode(response.value)
        except Exception:
            log.debug("cannot decode backplane at %s", route_text(route), exc_info=True)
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

    def cn_node(self, route: Route) -> int | None:
        response = self._request(route, CN_NODE)
        if response is None or response.value is None:
            return None
        value = response.value
        if isinstance(value, int):
            return value
        if isinstance(value, (bytes, bytearray)) and value:
            return value[0]
        return None

    def flex_modules(self, route: Route) -> tuple[int, ...] | None:
        response = self._request(route, FLEX_MODULES)
        if response is None or not isinstance(response.value, (bytes, bytearray)):
            return None
        value = bytes(response.value)
        codes: list[int] = []
        for index in range(0, len(value) - 1, 2):
            pair = value[index : index + 2]
            if pair == b"\x00\x0f":
                break
            codes.append(int.from_bytes(pair, "little"))
        return tuple(codes)

    def module_name(self, route: Route) -> str | None:
        response = self._request(route, {**MODULE_NAME, "data_type": STRING})
        if response is None:
            response = self._request(route, MODULE_NAME)
        if response is None:
            return None
        return _text(response.value)

    def program_name(self, route: Route) -> str | None:
        response = self._request(route, {**PROGRAM_NAME, "data_type": STRING})
        if response is None:
            response = self._request(route, PROGRAM_NAME)
        if response is None:
            return None
        return _text(response.value)


def _text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value
    elif isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        # CIP strings often start with a one- or two-byte length.
        if len(raw) >= 2 and raw[0] == len(raw) - 2:
            raw = raw[2:]
        elif len(raw) >= 1 and raw[0] == len(raw) - 1:
            raw = raw[1:]
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(value)
    text = text.replace("\x00", "").strip()
    return text or None


__all__ = ["Pycomm3Transport"]
