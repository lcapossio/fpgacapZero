# SPDX-License-Identifier: Apache-2.0

"""Register transport on the Icey rev-1 programming SPI bus."""

import time

from .transport import Transport


class IceySpiTransport(Transport):
    """Use the FT2232H channel A after SRAM configuration.

    The flash shares CS and MISO with the FPGA. Confirm its ID and put it
    in deep power-down before sending any debug reads. The FPGA uses a
    pull-up and releases MISO during flash commands and debug writes.
    """

    DEFAULT_URL = "ftdi://ftdi:2232h/1"
    SPI_HZ = 1_000_000
    CMD_READ = 0xF1
    CMD_WRITE = 0xF2
    _CDONE = 1 << 5
    _FLASH_ID = b"\xef\x40\x18"
    _FLASH_IDLE = b"\xff" * 3

    def __init__(self, url: str = DEFAULT_URL) -> None:
        self.url = url
        self._controller = None
        self._spi = None
        self._wake_flash = False

    def connect(self) -> None:
        if self._controller is not None:
            return
        if self.url.rsplit("/", 1)[-1] != "1":
            raise RuntimeError("Icey SPI requires a channel A FTDI URL ending in /1.")
        try:
            from pyftdi.ftdi import Ftdi
            from pyftdi.spi import SpiController
        except ImportError as exc:
            raise RuntimeError("Icey SPI requires pyftdi. Install fpgacapzero[spi].") from exc

        self._forget_hub_state()
        # An unconfigured Icey can drive SCK and CS while attempting flash
        # boot. Check CDONE with all FTDI pins as inputs before driving SPI.
        probe = Ftdi()
        try:
            probe.open_bitbang_from_url(self.url, direction=0)
            if not probe.read_pins() & self._CDONE:
                raise RuntimeError("Icey CDONE is low. Load icey.bin into SRAM first.")
        finally:
            probe.close(freeze=True)

        # Only ADBUS3 is a CS output. Leave CRESET_B (ADBUS4) to the board
        # pull-up and CDONE (ADBUS5) as an input throughout the session.
        self._controller = SpiController(cs_count=1)
        try:
            self._controller.configure(self.url, frequency=self.SPI_HZ)
            self._spi = self._controller.get_port(0, freq=self.SPI_HZ, mode=0)
            if not self._controller.get_gpio().read() & self._CDONE:
                raise RuntimeError("Icey CDONE is low. Load icey.bin into SRAM first.")
            self._flash_command(0xAB)  # Release power-down, if a previous session left it asleep.
            flash_id = self._read_flash_id()
            if flash_id != self._FLASH_ID:
                raise RuntimeError(f"Unexpected Icey flash JEDEC ID {flash_id.hex(' ')}.")
            self._wake_flash = True
            self._flash_command(0xB9)
            if self._read_flash_id() != self._FLASH_IDLE:
                raise RuntimeError("Icey flash did not release MISO in deep power-down.")
            if self.read_reg(0xF000) & 0xFFFF != 0x434D:  # MGR_VERSION, core ID CM
                raise RuntimeError("Icey SPI debug image not found. Load icey.bin into SRAM.")
        except BaseException:
            try:
                self.close()
            except Exception:
                pass  # Preserve the connection failure.
            raise

    def close(self) -> None:
        controller = self._controller
        if controller is None:
            return
        try:
            self._release_ownership_on_close()
            if self._wake_flash:
                self._flash_command(0xAB)
        finally:
            inputs_released = False
            try:
                # Reset mode restores UART outputs on SCK, MISO and CRESET_B.
                # Leave the shared pins as inputs when releasing the USB port.
                ftdi = controller.ftdi
                if ftdi.is_connected:
                    ftdi.set_bitmode(0, ftdi.BitMode.BITBANG)
                inputs_released = True
            finally:
                try:
                    controller.close(freeze=inputs_released)
                finally:
                    self._controller = None
                    self._spi = None
                    self._wake_flash = False

    def _exchange(self, data: bytes) -> bytes:
        if self._spi is None:
            raise RuntimeError("Icey SPI is not connected.")
        reply = bytes(self._spi.exchange(data, duplex=True))
        if len(reply) != len(data):
            raise RuntimeError(f"Icey SPI received {len(reply)} of {len(data)} bytes.")
        return reply

    def _flash_command(self, command: int) -> None:
        self._exchange(bytes([command]))
        time.sleep(0.001)  # Exceeds both flash power-down and wake-up times.

    def _read_flash_id(self) -> bytes:
        return self._exchange(b"\x9f\x00\x00\x00")[1:]

    def select_chain(self, chain: int) -> None:
        if chain != 1:
            raise ValueError("Icey SPI exposes one logical chain (chain 1).")

    def read_reg(self, addr: int) -> int:
        request = bytes([self.CMD_READ]) + addr.to_bytes(2, "big") + bytes(5)
        return int.from_bytes(self._exchange(request)[4:], "big")

    def write_reg(self, addr: int, value: int) -> None:
        request = bytes([self.CMD_WRITE]) + addr.to_bytes(2, "big")
        self._exchange(request + (value & 0xFFFF_FFFF).to_bytes(4, "big") + b"\x00")

    def read_block(self, addr: int, words: int) -> list[int]:
        return [self.read_reg(addr + 4 * index) for index in range(words)]
