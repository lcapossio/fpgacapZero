# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Leonardo Capossio - bard0 design - <hello@bard0.com>

"""Host-driver contract for the P4 advisory seam lock.

The RTL is checked by tb/fcapz_seam_lock_tb.sv and tb/fcapz_ela_axi_lock_tb.sv.
What those cannot check is the *driver* half of the protocol, which is where the
lock is easiest to get wrong:

  * CAPS must be consulted first -- on a LOCK_EN=0 build the LOCK register reads
    0 through the core's default mux, and a driver that skips CAPS reads that 0
    as "free" and concludes it won;
  * a claim readback of 0 means "has not landed yet", NOT "lost". Treating it as
    a loss leaks the lock, so the driver must retry;
  * only a different non-zero token is a loss, and it must be reported, not
    papered over;
  * lock reads must use the transport's stable read. JTAG reads are
    stale-first, and a stale readback of our own token after a lost re-claim is a
    false win -- exactly the race the lock exists to prevent;
  * the lock must be held across the whole operation and released afterwards,
    including when force_idle fails.
"""

from __future__ import annotations

import contextlib
import unittest
from unittest.mock import patch

from fcapz.analyzer import Analyzer, CaptureConfig, LockLostError, TriggerConfig

_ADDR_STATUS = 0x0008
_ADDR_COMPARE_CAPS = 0x00E0
_COMPARE_CAPS_SEAM_LOCK = 1 << 31
_ADDR_LOCK_CAPS = 0xFFF4
_ADDR_LOCK = 0xFFF8
_ADDR_LOCK_REL = 0xFFFC
_CAPS_MAGIC = 0x4C4B0001
_FORCE_KEY = 0x464F5243

_TOKEN = 0x4A544147


class FakeTransport:
    """Duck-typed transport with a register file and a stale-first read.

    ``read_reg`` returns the value from *before* the most recent write to that
    address the first time it is read after a write -- the JTAG shift-register
    behaviour the real transport has. ``read_reg_stable`` does not. The lock
    driver must use the latter.
    """

    def __init__(self, caps: int = _CAPS_MAGIC, announce: bool | None = None) -> None:
        # A LOCK_EN=1 build announces the lock in COMPARE_CAPS bit 31; without
        # the lock, CAPS is a DATA-window word and can read anything.
        self.lock_present = (caps == _CAPS_MAGIC) if announce is None else announce
        self.mem: dict[int, int] = {
            _ADDR_LOCK_CAPS: caps,
            _ADDR_LOCK: 0,
            _ADDR_COMPARE_CAPS: _COMPARE_CAPS_SEAM_LOCK if self.lock_present else 0,
        }
        self.stale: dict[int, int] = {}
        self.ops: list[tuple] = []
        # Hardware semantics of fcapz_seam_lock, so the test exercises the
        # driver against the real register behaviour rather than a mock.
        self.owner = 0

    @contextlib.contextmanager
    def transaction_lock(self):
        yield self

    @contextlib.contextmanager
    def slot_scope(self, selection=None, chain=None):
        yield self

    def select_chain(self, chain: int) -> None:  # pragma: no cover - trivial
        pass

    def write_reg(self, addr: int, value: int) -> None:
        addr &= 0xFFFF
        value &= 0xFFFFFFFF
        self.ops.append(("w", addr, value))
        if self.lock_present and addr == _ADDR_LOCK:
            if value != 0 and self.owner in (0, value):
                self.owner = value
        elif self.lock_present and addr == _ADDR_LOCK_REL:
            if value == _FORCE_KEY or (self.owner != 0 and value == self.owner):
                self.owner = 0
        else:
            self.stale[addr] = self.mem.get(addr, 0)
            self.mem[addr] = value

    def _value(self, addr: int) -> int:
        if self.lock_present and addr == _ADDR_LOCK:
            return self.owner
        return self.mem.get(addr, 0)

    def read_reg(self, addr: int) -> int:
        addr &= 0xFFFF
        self.ops.append(("r", addr))
        if addr in self.stale:
            return self.stale.pop(addr)
        return self._value(addr)

    def read_reg_stable(self, addr: int) -> int:
        addr &= 0xFFFF
        self.ops.append(("stable", addr))
        self.stale.pop(addr, None)
        return self._value(addr)

def _analyzer(transport: FakeTransport) -> Analyzer:
    return Analyzer(transport)


class SeamLockDriverTest(unittest.TestCase):
    def test_caps_distinguishes_absent_from_free(self):
        present = _analyzer(FakeTransport(caps=_CAPS_MAGIC))
        self.assertTrue(present.lock_supported())

        absent_t = FakeTransport(caps=0)
        absent = _analyzer(absent_t)
        self.assertFalse(absent.lock_supported())
        # The trap: LOCK also reads 0 on such a build. Claiming must fail loudly
        # rather than silently "succeeding" on that 0.
        self.assertEqual(absent_t.read_reg(_ADDR_LOCK), 0)
        with self.assertRaises(RuntimeError) as ctx:
            absent.claim(_TOKEN, timeout=0.05)
        self.assertIn("no seam lock", str(ctx.exception))

    def test_magic_in_a_data_word_is_not_a_lock(self):
        # Without the lock the CAPS address is a DATA-window word; a sample
        # that happens to equal the magic must not be read as a lock.
        t = FakeTransport(caps=_CAPS_MAGIC, announce=False)
        self.assertFalse(_analyzer(t).lock_supported())

    def test_claim_and_release_round_trip(self):
        t = FakeTransport()
        a = _analyzer(t)
        a.claim(_TOKEN, timeout=0.5)
        self.assertEqual(a.lock_owner(), _TOKEN)
        a.release(_TOKEN)
        self.assertEqual(a.lock_owner(), 0)

    def test_token_zero_is_rejected_before_any_bus_access(self):
        t = FakeTransport()
        a = _analyzer(t)
        with self.assertRaises(ValueError):
            a.claim(0)
        self.assertEqual([op for op in t.ops if op[0] == "w"], [])

    def test_tokens_that_do_not_fit_are_rejected_before_any_bus_access(self):
        # Cut to 32 bits, 0x1_1111_1111 is another client's 0x1111_1111.
        t = FakeTransport()
        t.owner = 0x11111111
        a = _analyzer(t)
        for token in (0x111111111, -1):
            for call in (a.claim, a.release):
                with self.subTest(token=token, call=call.__name__):
                    with self.assertRaisesRegex(ValueError, "32 bits"):
                        call(token)
        self.assertEqual(t.owner, 0x11111111)
        self.assertFalse(any(op[0] == "w" for op in t.ops))

    def test_a_claim_whose_readback_fails_is_released(self):
        for error in (OSError("cable"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                t = FakeTransport()
                a = _analyzer(t)
                stable = t.read_reg_stable

                def read(addr, error=error, stable=stable):
                    if addr == _ADDR_LOCK:
                        raise error
                    return stable(addr)

                with patch.object(t, "read_reg_stable", side_effect=read):
                    with self.assertRaises(type(error)):
                        with a.owned(_TOKEN):
                            self.fail("the body must not run")
                self.assertEqual(t.owner, 0)

    def test_a_failed_release_does_not_hide_the_readback_error(self):
        t = FakeTransport()
        a = _analyzer(t)
        a.lock_supported()
        with (patch.object(t, "read_reg_stable", side_effect=OSError("readback")),
              patch.object(a, "lock_supported", return_value=True),
              patch.object(a, "release", side_effect=RuntimeError("release"))):
            with self.assertRaisesRegex(OSError, "readback"):
                a.claim(_TOKEN)

    def test_a_claim_that_reads_zero_until_the_timeout_is_released(self):
        t = FakeTransport()
        a = _analyzer(t)
        with patch.object(a, "_lock_read", return_value=0):
            with patch.object(a, "lock_supported", return_value=True):
                with self.assertRaises(RuntimeError):
                    a.claim(_TOKEN, timeout=0)
        self.assertEqual(t.owner, 0)

    def test_a_live_owner_is_reported_as_a_loss(self):
        t = FakeTransport()
        t.owner = 0xDEADBEEF
        a = _analyzer(t)
        with self.assertRaises(RuntimeError) as ctx:
            a.claim(_TOKEN, timeout=0.05, poll_interval=0.001)
        self.assertIn("deadbeef", str(ctx.exception).lower())

    def test_a_readback_of_zero_is_retried_not_treated_as_a_loss(self):
        """The lock leaks if 0 is read as 'lost'."""

        class SlowClaim(FakeTransport):
            def __init__(self) -> None:
                super().__init__()
                self.writes_seen = 0

            def write_reg(self, addr: int, value: int) -> None:
                # The first claim write is swallowed, as if it were still in
                # flight when the readback was issued.
                if addr == _ADDR_LOCK:
                    self.writes_seen += 1
                    if self.writes_seen == 1:
                        self.ops.append(("w", addr, value))
                        return
                super().write_reg(addr, value)

        t = SlowClaim()
        a = _analyzer(t)
        a.claim(_TOKEN, timeout=0.5, poll_interval=0.001)
        self.assertEqual(t.owner, _TOKEN)
        self.assertGreaterEqual(t.writes_seen, 2)

    def test_lock_reads_use_the_stable_accessor(self):
        """A stale readback of our own token after a lost re-claim is a false win."""
        t = FakeTransport()
        a = _analyzer(t)
        a.claim(_TOKEN, timeout=0.5)
        a.release(_TOKEN)
        # Another client takes it. A stale-first plain read would still answer
        # with our old token; the verified read must not.
        t.owner = 0xC0FFEE01
        t.stale[_ADDR_LOCK] = _TOKEN
        with self.assertRaisesRegex(RuntimeError, "c0ffee01"):
            a.claim(_TOKEN, timeout=0)
        self.assertEqual(a.lock_owner(), 0xC0FFEE01)
        self.assertIn(("stable", _ADDR_LOCK), t.ops)
        self.assertFalse(any(op == ("r", _ADDR_LOCK) for op in t.ops))

    def test_owned_releases_even_when_the_body_raises(self):
        t = FakeTransport()
        a = _analyzer(t)
        with self.assertRaises(ZeroDivisionError):
            with a.owned(_TOKEN):
                self.assertEqual(t.owner, _TOKEN)
                raise ZeroDivisionError
        self.assertEqual(t.owner, 0)

    def test_a_failed_release_does_not_hide_the_body_error(self):
        t = FakeTransport()
        a = Analyzer(t)
        write = t.write_reg

        def failing(addr, value):
            if addr == _ADDR_LOCK_REL:
                raise OSError("cable gone")
            write(addr, value)

        with patch.object(t, "write_reg", failing):
            with self.assertLogs("fcapz.analyzer", "WARNING"):
                with self.assertRaisesRegex(ValueError, "the body"):
                    with a.owned(_TOKEN):
                        raise ValueError("the body")
            # Without an error in the body, the failed release is the error.
            t.mem[_ADDR_LOCK] = 0
            with self.assertRaisesRegex(OSError, "cable gone"):
                with a.owned(_TOKEN):
                    pass

    def test_owned_inside_a_claim_leaves_the_release_to_the_claimer(self):
        for outer in ("owned", "claim"):
            for fails in (False, True):
                with self.subTest(outer=outer, fails=fails):
                    t = FakeTransport()
                    a = _analyzer(t)
                    if outer == "claim":
                        a.claim(_TOKEN)
                    with a.owned(_TOKEN) if outer == "owned" else contextlib.nullcontext():
                        with contextlib.suppress(ZeroDivisionError):
                            with a.owned(_TOKEN):
                                if fails:
                                    raise ZeroDivisionError
                        self.assertEqual(t.owner, _TOKEN)
                        t.owner = 0xDEADBEEF
                        with self.assertRaises(LockLostError):
                            a.reset()

    def test_nested_owned_releases_once_at_the_outer_end(self):
        t = FakeTransport()
        a = _analyzer(t)
        with a.owned(_TOKEN):
            with a.owned(_TOKEN):
                pass
            self.assertEqual(t.owner, _TOKEN)
        self.assertEqual(t.owner, 0)
        self.assertEqual([op for op in t.ops if op[:2] == ("w", _ADDR_LOCK_REL)],
                         [("w", _ADDR_LOCK_REL, _TOKEN)])

    def test_owned_inside_a_lost_claim_does_not_take_the_lock_again(self):
        t, a = self._held()
        t.owner = 0
        with self.assertRaises(LockLostError):
            with a.owned(_TOKEN):
                self.fail("entered without the lock")
        self.assertEqual([op for op in t.ops if op[0] == "w"], [])

    def test_a_failure_inside_a_claim_does_not_end_it(self):
        config = CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=16,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xff),
        )
        t = FakeTransport()
        a = _analyzer(t)
        a.claim(_TOKEN)
        with patch.object(a, "configure", side_effect=ValueError("bad config")):
            with self.assertRaisesRegex(ValueError, "bad config"):
                a.claim_and_idle(_TOKEN, config)
        self.assertEqual((t.owner, a._lock_token), (_TOKEN, _TOKEN))
        with patch.object(a, "_lock_read", side_effect=OSError("glitch")):
            with patch.object(a, "lock_supported", return_value=True):
                with self.assertRaisesRegex(OSError, "glitch"):
                    a.claim(_TOKEN)
        self.assertEqual((t.owner, a._lock_token), (_TOKEN, _TOKEN))

    def test_a_nan_claim_timeout_ends(self):
        t = FakeTransport()
        t.owner = 0xDEADBEEF
        with self.assertRaisesRegex(RuntimeError, "deadbeef"):
            _analyzer(t).claim(_TOKEN, timeout=float("nan"))

    def test_a_fractional_token_is_not_rounded(self):
        t = FakeTransport()
        with self.assertRaises(TypeError):
            Analyzer(t).claim(1.9)
        self.assertEqual(t.mem[_ADDR_LOCK], 0)

    def test_claim_and_idle_releases_when_force_idle_fails(self):
        t = FakeTransport()
        a = _analyzer(t)
        # STATUS never goes idle: armed stays set, and the fake's CTRL reset
        # does not clear it, whichever read force_idle polls with.
        t.mem[_ADDR_STATUS] = 0x1
        config = CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=16,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xff),
        )
        with patch.object(a, "configure") as configure:
            with self.assertRaisesRegex(RuntimeError, "force_idle"):
                a.claim_and_idle(_TOKEN, config, timeout=0.5)
        configure.assert_called_once_with(config)
        self.assertEqual(t.owner, 0, "a failed force_idle must not leave the lock held")

    def test_claim_and_idle_leaves_contended_configuration_alone(self):
        t = FakeTransport()
        t.owner = 0xDEADBEEF
        a = _analyzer(t)
        config = CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=16,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xff),
        )
        with self.assertRaisesRegex(RuntimeError, "deadbeef"):
            a.claim_and_idle(_TOKEN, config, timeout=0)
        self.assertEqual([op for op in t.ops if op[0] == "w"], [("w", _ADDR_LOCK, _TOKEN)])
        self.assertEqual(t.owner, 0xDEADBEEF)

    def _held(self):
        """A claim, then a hardware reset that frees the lock, then another
        client's claim."""
        t = FakeTransport()
        a = _analyzer(t)
        a.claim(_TOKEN)
        t.owner = 0xDEADBEEF
        t.ops.clear()
        return t, a

    def test_a_lost_lock_stops_every_step_before_it_writes(self):
        config = CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=16,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xff),
        )
        for name, args in (
            ("configure", (config,)), ("force_idle", ()), ("reset", ()), ("arm", ()),
        ):
            for owner in (0xDEADBEEF, 0):  # 0: nobody has claimed it since
                with self.subTest(step=name, owner=owner):
                    t, a = self._held()
                    t.owner = owner
                    with self.assertRaisesRegex(LockLostError, "0x4a544147"):
                        getattr(a, name)(*args)
                    self.assertEqual([op for op in t.ops if op[0] == "w"], [])

    def test_a_lock_lost_during_a_wait_stops_the_write_after_it(self):
        # The previous command is still crossing at the first check, and the
        # lock changes hands while it is polled.
        for name in ("force_idle", "reset", "arm"):
            with self.subTest(step=name):
                t = FakeTransport()
                a = _analyzer(t)
                a.claim(_TOKEN)
                t.ops.clear()
                t.mem[_ADDR_STATUS] = 1 << 4
                read = t.read_reg

                def lose(addr, t=t, read=read):
                    value = read(addr)
                    if addr == _ADDR_STATUS and value:
                        t.owner = 0xDEADBEEF
                        t.mem[_ADDR_STATUS] = 0
                    return value

                t.read_reg = lose
                with self.assertRaises(LockLostError):
                    getattr(a, name)()
                self.assertEqual([op for op in t.ops if op[0] == "w"], [])

    def test_a_lock_lost_during_claim_and_idle_is_reported(self):
        t = FakeTransport()
        a = _analyzer(t)
        config = CaptureConfig(
            pretrigger=1, posttrigger=1, sample_width=8, depth=16,
            trigger=TriggerConfig(mode="value_match", value=0, mask=0xff),
        )

        def lose(*_args):
            t.owner = 0xDEADBEEF

        with patch.object(a, "configure"), patch.object(a, "force_idle", side_effect=lose):
            with self.assertRaises(LockLostError):
                a.claim_and_idle(_TOKEN, config)
        self.assertEqual(t.owner, 0xDEADBEEF, "the new owner keeps the lock")
        # And the claim is over: nothing is checked any more.
        a._check_lock_held()

    def test_the_lock_is_checked_only_while_claimed(self):
        t = FakeTransport()
        a = _analyzer(t)
        a.reset()
        self.assertNotIn(("stable", _ADDR_LOCK), t.ops)
        a.claim(_TOKEN)
        a.reset()
        self.assertIn(("stable", _ADDR_LOCK), t.ops)
        a.release(_TOKEN)
        t.ops.clear()
        a.reset()
        self.assertNotIn(("stable", _ADDR_LOCK), t.ops)
        # A failed reclaim does not forget that the first claim is gone.
        a.claim(_TOKEN)
        t.owner = 0xDEADBEEF
        with self.assertRaisesRegex(RuntimeError, "deadbeef"):
            a.claim(_TOKEN, timeout=0)
        with self.assertRaises(LockLostError):
            a.reset()

    def test_force_release_breaks_another_owner(self):
        t = FakeTransport()
        t.owner = 0xDEADBEEF
        a = _analyzer(t)
        a.force_release()
        self.assertEqual(t.owner, 0)

    def test_force_release_key_is_reserved_for_revocation(self):
        t = FakeTransport()
        t.owner = 0xDEADBEEF
        a = _analyzer(t)
        with self.assertRaisesRegex(ValueError, "reserved for force release"):
            a.claim(0x464F5243, timeout=0)
        with self.assertRaisesRegex(ValueError, "reserved for force release"):
            a.release(0x464F5243)
        self.assertEqual(t.owner, 0xDEADBEEF)
        self.assertFalse(any(op[0] == "w" for op in t.ops))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
