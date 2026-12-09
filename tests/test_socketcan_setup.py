"""Exercise external CAN setup and recovery without opening an interface."""

import asyncio
import logging
import os
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

EXAMPLES = Path(__file__).resolve().parents[1] / "python"


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux SocketCAN")
class ExternalSocketCanSetupTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        global common_init, common_socketcan, sdk
        paths = patch.object(sys, "path", [str(EXAMPLES), *sys.path])
        paths.start()
        cls.addClassCleanup(paths.stop)
        modules = patch.dict(sys.modules, {
            "logger": SimpleNamespace(getLogger=lambda level: logging.getLogger("test_can"))
        })
        modules.start()
        cls.addClassCleanup(modules.stop)
        import common_init
        import common_socketcan
        from common_imports import sdk
        if sdk is None:
            raise unittest.SkipTest("requires the Stark SDK")

    def setUp(self):
        self.sock = Mock()
        self.make_socket = patch.object(common_socketcan.socket, "socket", return_value=self.sock)
        self.make_socket.start()
        self.addCleanup(self.make_socket.stop)
        self.addCleanup(common_socketcan.socketcan_close)
        self.client = SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(
            hardware_type=sdk.StarkHardwareType.Revo2Basic, serial_number="demo",
            firmware_version="demo", description="demo")))
        self.init = self.enter_patch(sdk, "init_device_handler", return_value=self.client)
        self.tx = self.enter_patch(sdk, "set_can_tx_callback")
        self.rx = self.enter_patch(sdk, "set_can_rx_callback")

    def enter_patch(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    async def test_fd_routes_extended_frames_and_variable_reply_length(self):
        ctx = await common_init.init_socketcan_external("virtual0", 126, True)
        self.assertIsNotNone(ctx)
        self.assertEqual(self.init.call_args.args[:2], (sdk.StarkProtocolType.CanFd, 1))
        self.sock.setsockopt.assert_called_once()
        self.tx.call_args.args[0](126, 0x007e0108, list(range(24)))
        self.assertEqual(len(self.sock.send.call_args.args[0]), 72)
        self.sock.bind.assert_called_once_with(("virtual0",))
        self.sock.recv.return_value = struct.pack(common_socketcan.CANFD_FRAME_FMT,
                                                 0x807e0103, 3, 0, 0, b"abc")
        self.assertEqual(self.rx.call_args.args[0](126, 0x007e0108, 1),
                         (0x007e0103, b"abc"))
        await common_init.cleanup_context(ctx)
        self.sock.close.assert_called_once()

    async def test_classic_retains_eight_byte_frames(self):
        ctx = await common_init.init_socketcan_external("virtual1", 126, False)
        self.assertEqual(self.init.call_args.args[:2], (sdk.StarkProtocolType.Can, 1))
        self.tx.call_args.args[0](126, 0x7e, list(range(8)))
        self.assertEqual(len(self.sock.send.call_args.args[0]), 16)
        self.sock.setsockopt.assert_not_called()
        await common_init.cleanup_context(ctx)
        self.sock.close.assert_called_once()

    async def test_device_query_failure_releases_socket(self):
        self.client.get_device_info.side_effect = RuntimeError("missing")
        self.assertIsNone(await common_init.init_socketcan_external("virtual1", 126, False))
        self.sock.close.assert_called_once()

    async def test_cancellation(self):
        self.client.get_device_info.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await common_init.init_socketcan_external("virtual1", 126, True)
        self.sock.close.assert_called_once()

    async def test_rejected_second_open_preserves_first_owner(self):
        with patch.dict(os.environ, {"STARK_SOCKETCAN_IFACE": "original"}):
            first = await common_init.init_socketcan_external("virtual1", 126, False)
            self.assertIsNotNone(first)
            self.assertIsNone(await common_init.init_socketcan_external("virtual2", 126, True))
            self.sock.close.assert_not_called()
            self.assertEqual(os.environ["STARK_SOCKETCAN_IFACE"], "original")
            await common_init.cleanup_context(first)
            second = await common_init.init_socketcan_external("virtual2", 126, True)
            self.assertIsNotNone(second)
            self.assertTrue(common_socketcan._is_canfd)
            await common_init.cleanup_context(second)
            self.assertEqual(self.sock.close.call_count, 2)

    async def test_bind_failure_closes_only_the_unbound_socket(self):
        self.sock.bind.side_effect = OSError("bind failed")
        self.assertIsNone(await common_init.init_socketcan_external("virtual2", 126, True))
        self.sock.close.assert_called_once()
        self.assertIsNone(common_socketcan._sock)
