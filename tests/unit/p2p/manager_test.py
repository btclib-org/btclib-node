# Copyright (c) The btclib developers
# Distributed under the MIT software license, see the accompanying
# LICENSE file or https://opensource.org/license/mit for the full text.

"""Which peers the manager keeps, drops and reaches for.

The functional tests connect two nodes that stay connected. What this
is about is the housekeeping around that: a peer that has gone quiet, a
peer that cannot be dialled, an address already connected to, and the
messages addressed to a connection that is no longer there.

`bitcoind` here is the release `integration-bitcoind.yml` pins.
"""

import asyncio
import errno
import json
import math
import random
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import warnings
from concurrent.futures import Future
from contextlib import ExitStack, closing, suppress
from dataclasses import replace
from functools import partial
from ipaddress import IPv4Address, IPv6Address, ip_address
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, cast, override
from unittest.mock import AsyncMock

import pytest
from bitcoin_core_rpc import RPCErrorCode
from btclib.p2p.address import Addr, ServiceFlags
from btclib.p2p.addrv2 import BIP155Network, NetworkAddressV2, addr_entry
from btclib.p2p.keepalive import Ping
from btclib.p2p.limits import MAX_ADDR_TO_SEND, PROTOCOL_VERSION

from btclib_node import clock as clock_module
from btclib_node.chains import Main, RegTest
from btclib_node.config import (
    DEFAULT_FULL_RELAY_INBOUND_PCT,
    DEFAULT_MAX_PEER_CONNECTIONS,
    BindAddress,
    masked_address,
    masked_permissioned_address,
)
from btclib_node.constants import (
    DEFAULT_MAXRECEIVEBUFFER,
    DEFAULT_MAXSENDBUFFER,
    NodeStatus,
    P2pConnStatus,
)
from btclib_node.log import Logger
from btclib_node.p2p import address as address_module
from btclib_node.p2p import manager as manager_module
from btclib_node.p2p.address import (
    SEEDS_SERVICE_FLAGS,
    PeerDB,
    endpoint_key,
    fixed_seed_addresses,
    host_key,
    internal_source,
    peer_address,
    service_key,
)
from btclib_node.p2p.anchors import dump_anchors, read_anchors
from btclib_node.p2p.banman import (
    DUMP_BANS_INTERVAL,
    BanMan,
    SpecialAddress,
    Subnet,
    lookup_subnet,
)
from btclib_node.p2p.connection import (
    AddrKnown,
    Connection,
    PeerStats,
    local_services,
)
from btclib_node.p2p.eviction import Network, get_network, net_group
from btclib_node.p2p.main import handle_p2p_handshake
from btclib_node.p2p.manager import (
    IPV6_PROTECTION_LEVEL,
    PROTECTION_LEVEL_UNRESTRICTED,
    P2pManager,
    socket_address,
)
from btclib_node.p2p.netif import local_addresses
from btclib_node.p2p.permissions import NetPermissionFlags, Whitelist
from btclib_node.p2p.protocol_version import BIP0031_VERSION
from btclib_node.p2p.selfannounce import LOCAL_BIND, LOCAL_MANUAL, LocalService
from btclib_node.p2p.transport import TransportInfo, TransportProtocolType
from btclib_node.p2p.tx_checks import TxChecks
from btclib_node.p2p.v2transport import V1PeerRefusedError, V2Transport
from btclib_node.rpc.callbacks import add_connection
from btclib_node.rpc.errors import RpcError

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable, Iterator, Sequence
    from pathlib import Path

    from btclib.p2p.payload import Payload

    from btclib_node import Node
    from btclib_node.p2p.eviction import EvictionCandidate
from tests import (
    ListenerEndedError,
    debug_recorder,
    generate_random_transaction,
    get_random_port,
    log_recorder,
    taken_port_bind_error,
    wait_until,
    wait_until_listening,
)
from tests.secret_free import assert_secret_free
from tests.unit.rolling_bloom_test import a_small_filter
from tests.unit.rpc import LEAK_ADDRESSES, LEAK_HEX, LEAK_I2P_WIF, LEAK_WIF


def a_conn(
    conn_id: int,
    *,
    status: P2pConnStatus = P2pConnStatus.Connected,
    last_receive: float | None = None,
    last_send: float | None = None,
    ping_start: float | None = None,
    connected_time: int | None = None,
    address: NetworkAddressV2 | None = None,
    relay_tx: bool = True,
    feefilter: int = 0,
    nonce: int | None = None,
    inbound: bool = False,
    automatic: bool = False,
    protocol: int = PROTOCOL_VERSION,
    block_relay: bool = False,
    feeler: bool = False,
    addr_fetch: bool = False,
    permissions: NetPermissionFlags = NetPermissionFlags.NONE,
    addr_name: str | None = None,
    reconnect_v1: bool = False,
    inbound_onion: bool = False,
) -> Any:
    """Build a `Connection` double: no socket, its own `sent`/`stopped` logs.

    `reconnect_v1` is what its transport answers `should_reconnect_v1`,
    and its `stats` count an octet each way, a peer heard from and sent to.

    `send_ping` on this double records a ping and stamps `ping_start`,
    and `ping_sent` too unless `protocol` is `BIP0031_VERSION` or below,
    as the real one does. `ping_start` defaults to now, a ping just
    sent, and `last_send` to `last_receive`. `nonce` defaults to
    `None`, the same as a real `Connection` that has not sent a
    `version` yet -- `promote_connection` and `remove_connection` both
    read it back to clear `pending_outbound_nonces`.
    """
    default_address = peer_address("1.2.3.4", 18444)
    conn = SimpleNamespace(
        id=conn_id,
        status=status,
        address=address or default_address,
        last_receive=time.time() if last_receive is None else last_receive,
        last_send=(
            (time.time() if last_receive is None else last_receive)
            if last_send is None
            else last_send
        ),
        ping_start=time.time() if ping_start is None else ping_start,
        connected_time=int(time.time()) if connected_time is None else connected_time,
        ping_sent=0,
        pause_send=False,
        pause_send_since=0.0,
        relay_tx=relay_tx,
        feefilter=feefilter,
        nonce=nonce,
        inbound=inbound,
        inbound_onion=inbound_onion,
        # `get_network`, which answers for the onion address some tests
        # give a double, where `net_class` raises
        connected_through_network=(
            Network.ONION if inbound_onion else get_network(address or default_address)
        ),
        automatic=automatic,
        version_message=SimpleNamespace(
            version=protocol,
            addr_recv=SimpleNamespace(ip=ip_address("::"), port=0),
        ),
        block_relay=block_relay,
        feeler=feeler,
        addr_fetch=addr_fetch,
        permissions=permissions,
        addr_name=addr_name,
        transport=SimpleNamespace(
            should_reconnect_v1=lambda: reconnect_v1,
            get_info=lambda: TransportInfo(TransportProtocolType.V1),
        ),
        stats=PeerStats(bytes_sent=1, bytes_recv=1),
        addr_relay_enabled=False,
        next_local_addr_send=0.0,
        next_addr_send=0.0,
        addr_known=AddrKnown(),
        _addrs_to_send=[],
        _addrs_to_send_lock=threading.Lock(),
        prefer_addressv2=True,
        sent=[],
        stopped=[],
    )
    conn.send = conn.sent.append
    conn.stop = lambda: conn.stopped.append(True)
    # the queue is the real one's
    conn.push_address = Connection.push_address.__get__(conn)
    conn._push_address = Connection._push_address.__get__(conn)
    conn.replace_addresses = Connection.replace_addresses.__get__(conn)
    conn.take_addresses = Connection.take_addresses.__get__(conn)

    def send_ping() -> None:
        conn.ping_start = time.time()
        if protocol > BIP0031_VERSION:
            conn.ping_sent = conn.ping_start
        conn.sent.append("ping")

    conn.send_ping = send_ping
    return conn


def a_full_node(ip: str, port: int) -> NetworkAddressV2:
    """Build a peer advertising the services the dial loop requires."""
    return peer_address(ip, port, services=SEEDS_SERVICE_FLAGS)


def a_peer_db_stub(**attributes: Any) -> Any:
    """Build a `PeerDB` double good enough for `manage_connections`'s own loop.

    `holds_network` is on every one of them, answering that every
    network is held, so that no fixed seed is added where a test is not
    about them. `resolve_collisions` is too, a no-op counted in
    `resolved`, and `select_tried_collision` answers no collision.
    A `random_address` given is the draw `address_sampler` hands back,
    so each call of it is one draw of the pass, and a `random_new_address`
    the draw it hands back for `new_only`, a feeler's; the one not given
    refuses to be asked. `attempt` records every try in `tries`, by
    `endpoint_key`, which `last_try` reads, and its `count_failure` in
    `counted`: whether the table holds the
    endpoint is `PeerDB`'s own test. `connected` records every address it
    is told of in `connected_to`. `size` defaults to `0`, an empty
    table, so `_dns_address_seed` asks every seed at once with no wait
    unless a test overrides it.
    """
    tries: dict[bytes, float] = {}
    counted: list[bool] = []

    def attempt(address: NetworkAddressV2, *, count_failure: bool = False) -> None:
        tries[endpoint_key(address)] = time.time()
        counted.append(count_failure)

    resolved: list[None] = []
    connected: list[NetworkAddressV2] = []
    defaults: dict[str, Any] = {
        "resolve_collisions": lambda: resolved.append(None),
        "resolved": resolved,
        "select_tried_collision": lambda: None,
        "add_active_address": lambda address: None,
        "connected": connected.append,
        "connected_to": connected,
        "holds_network": lambda network_id: True,
        "size": 0,
        "tries": tries,
        "attempt": attempt,
        "counted": counted,
        "last_try": lambda address: tries.get(endpoint_key(address), 0.0),
    }
    if "random_address" in attributes or "random_new_address" in attributes:
        draw = attributes.pop("random_address", refuses_to_be_asked)
        new_draw = attributes.pop("random_new_address", refuses_to_be_asked)
        defaults["address_sampler"] = lambda *, new_only=False, network=None: (
            new_draw if new_only else draw
        )
    defaults.update(attributes)
    return SimpleNamespace(**defaults)


class AManagerFactory(Protocol):
    """The shape of the `a_manager` fixture below, for typing its callers."""

    def __call__(
        self,
        conns: Sequence[Any] = (),
        *,
        peer_db: Any = None,
        status: NodeStatus = NodeStatus.BlockSynced,
        port: int | None = None,
        connect: Sequence[str] = (),
        addnode_args: Sequence[str] = (),
        addnode_empty: int = 0,
        seednode: Sequence[str] = (),
        listen: bool = True,
        bind: Sequence[str] = (),
        whitebind: Sequence[str] = (),
        externalip: Sequence[str] = (),
        discover: bool | None = None,
        max_connections: int = DEFAULT_MAX_PEER_CONNECTIONS,
        inbound_relay_percent: int = DEFAULT_FULL_RELAY_INBOUND_PCT,
        forcednsseed: bool = False,
        fixed_seeds: bool = True,
        v2transport: bool = False,
        v1transport: bool = True,
    ) -> P2pManager:
        """Build a `P2pManager` seeded with `conns`, `peer_db` and `status`."""
        ...


@pytest.fixture
def a_manager(tmp_path: Path) -> Iterator[AManagerFactory]:
    """Build managers, and close their event loops however the test ends.

    Their data directory is one of the test's own, where `anchors.dat` is
    read and written.
    """
    made: list[P2pManager] = []
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    def make(
        conns: Sequence[Any] = (),
        *,
        peer_db: Any = None,
        status: NodeStatus = NodeStatus.BlockSynced,
        port: int | None = None,
        connect: Sequence[str] = (),
        addnode_args: Sequence[str] = (),
        addnode_empty: int = 0,
        seednode: Sequence[str] = (),
        listen: bool = True,
        bind: Sequence[str] = (),
        whitebind: Sequence[str] = (),
        externalip: Sequence[str] = (),
        discover: bool | None = None,
        max_connections: int = DEFAULT_MAX_PEER_CONNECTIONS,
        inbound_relay_percent: int = DEFAULT_FULL_RELAY_INBOUND_PCT,
        forcednsseed: bool = False,
        fixed_seeds: bool = True,
        v2transport: bool = False,
        v1transport: bool = True,
    ) -> P2pManager:
        # `18444` is regtest's own well-known port -- binding it for
        # real, as a plain default would, collides with a second suite
        # of this same tree on one machine, or a second worker of this
        # same run (btclib-org/btclib-node#678). `get_random_port()`
        # drawn fresh on every call, rather than once as a mutable
        # default would be, is what gives every manager built without
        # an explicit `port=` a port of its own.
        if port is None:
            port = get_random_port()
        node = SimpleNamespace(
            status=status,
            chain=RegTest(),
            is_initial_block_download=False,
            logger=SimpleNamespace(
                info=lambda *a: None,
                log_debug=lambda *a: None,
                exception=lambda *a: None,
                warning=lambda *a: None,
            ),
            # `broadcast_raw_transaction` sends nothing of its own: it
            # hands the transaction to this, the same queue a relayed
            # transaction goes through. btclib-org/btclib-node#141
            download_manager=SimpleNamespace(received_txs=[]),
            # `P2pManager.__init__` reads the `node.config` fields below
            # directly, not through `Config` itself: a plain namespace
            # is enough. `connect_given` mirrors what `Config.__init__`
            # itself derives from `connect` -- true whenever the
            # sequence is non-empty, `["0"]` included, which nothing
            # here constructs -- and `listen` defaults to `True` so every
            # existing caller here keeps binding and accepting.
            # `max_connections` defaults to `Config`'s own default for
            # the same reason. `connect`/`seednode` here stand in for
            # `Config`'s own parsed pairs, read only for their
            # truthiness at `run`'s own `-seednode is ignored` check;
            # `_connect_peers`/`_seednodes` themselves read
            # `connect_args`/`seednode_args`, the raw specs kept whole
            # end to end (btclib-org/btclib-node#1493).
            config=SimpleNamespace(
                connect=connect,
                connect_given=bool(connect),
                connect_args=tuple(connect),
                addnode_args=tuple(addnode_args),
                addnode_empty=addnode_empty,
                seednode=seednode,
                seednode_args=tuple(seednode),
                listen=listen,
                bind=tuple(bind),
                whitebind=tuple(whitebind),
                externalip=tuple(externalip),
                # `Config.__init__`'s own sentinel: `discover=None`
                # follows `listen` and `externalip`, an explicit value
                # winning over them, exactly as `Config.discover` itself
                # resolves.
                discover=(listen and not externalip) if discover is None else discover,
                max_connections=max_connections,
                inbound_relay_percent=inbound_relay_percent,
                dnsseed=not connect and max_connections > 0,
                forcednsseed=forcednsseed,
                fixed_seeds=fixed_seeds,
                pruned=False,
                # `Connection.local_services` reads this too, off a real
                # outbound connection's `own_version()`: without it that
                # connection's `run()` raises an unlogged
                # `AttributeError` and closes before its first
                # `sock_recv`.
                peerblockfilters=False,
                v2transport=v2transport,
                v1transport=v1transport,
                send_buffer_max_size=1000 * DEFAULT_MAXSENDBUFFER,
                receive_flood_size=1000 * DEFAULT_MAXRECEIVEBUFFER,
            ),
            # `Connection.own_version`'s own `start_height`
            # (btclib-org/btclib-node#722), 0 matching a fresh `Node`'s
            # own initial value (`__init__.py`).
            best_height=0,
            data_dir=data_dir,
        )
        # a peer db that refuses to be asked by default: a test that
        # should not reach for a peer proves it by the log staying quiet
        manager = P2pManager(
            cast("Node", node),
            port,
            cast(
                "PeerDB",
                peer_db
                or a_peer_db_stub(
                    is_empty=True,
                    random_address=refuses_to_be_asked,
                    query_dns_seed=asks_no_dns_server,
                ),
            ),
        )
        for conn in conns:
            manager.connections[conn.id] = conn
        made.append(manager)
        return manager

    yield make
    for manager in made:
        # stopped first where a test left it running: a loop cannot be
        # closed out from under the thread inside it, and a manager
        # thread outliving its test is non-daemon -- so a test that
        # fails before its own stop would otherwise take the run with
        # it rather than the test
        if manager.is_alive():
            manager.stop()
            manager.join(timeout=10)
        else:
            manager.loop.close()


async def one_pass(manager: P2pManager) -> bool:
    """Run the housekeeping loop's body exactly once, dial included.

    `ensure_future` queues the task's first step ahead of the timer, so
    the body runs before the cancel however slow the machine is. Two
    passes is this twice, rather than a sleep long enough for the loop's
    own -- which is a wait on the scheduler, and #46's shape.

    Core's own first dial pass waits its full 500ms before its first
    draw, the same as every later one (`_AUTOMATIC_DIAL_INTERVAL`'s own
    comment, at bitcoin/bitcoin@f0de87f040, the v32.1 tag), so
    production code carries no immediate-first-pass shortcut around
    that. This helper is the test-side clock advance instead: it wraps
    `_arm_dial_loop` for the life of this one call so that the instant
    it runs, `_last_dial_pass` is already `_AUTOMATIC_DIAL_INTERVAL` in
    the past, which is what lets the dozens of tests below drive a
    single pass that still dials, without a production divergence
    earning its keep only for them (btclib-org/btclib-node#1379).
    """

    def armed_and_due() -> None:
        # The class's own implementation, not `manager._arm_dial_loop`:
        # a second `one_pass` on the same manager must not wrap an
        # already-wrapped instance attribute left by the first call.
        P2pManager._arm_dial_loop(manager)
        manager._last_dial_pass -= manager_module._AUTOMATIC_DIAL_INTERVAL

    manager._arm_dial_loop = armed_and_due  # type: ignore[method-assign]
    task = asyncio.ensure_future(manager.manage_connections())
    await asyncio.sleep(0.05)
    still_running = not task.done()
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    return still_running


def test_removing_a_connection_that_is_not_there_changes_nothing(
    a_manager: AManagerFactory,
) -> None:
    """Removing an id nobody holds leaves the real connection untouched."""
    conn = a_conn(1)
    manager = a_manager([conn])
    manager.remove_connection(99)
    assert list(manager.connections) == [1]
    assert not conn.stopped


def test_removing_a_connection_stops_it(a_manager: AManagerFactory) -> None:
    """`remove_connection` both drops it from `connections` and stops it."""
    conn = a_conn(1)
    manager = a_manager([conn])
    manager.remove_connection(1)
    assert not manager.connections
    assert conn.stopped == [True]


@pytest.mark.parametrize(
    ("inbound", "block_relay", "feeler", "told"),
    [
        (False, False, False, True),
        (True, False, False, False),
        (False, True, False, False),
        (False, False, True, False),
    ],
    ids=["full outbound", "inbound", "block-relay-only", "feeler"],
)
def test_a_handshaken_full_outbound_connection_is_told_to_the_table_on_leaving(
    a_manager: AManagerFactory,
    *,
    inbound: bool,
    block_relay: bool,
    feeler: bool,
    told: bool,
) -> None:
    """ISS 1364: `FinalizeNode` calls `Connected` for a full outbound peer.

    Neither an inbound peer, nor a block-relay-only one, nor a feeler is.
    """
    conn = a_conn(1, inbound=inbound, block_relay=block_relay, feeler=feeler)
    peer_db = a_peer_db_stub(is_empty=True)
    manager = a_manager([conn], peer_db=peer_db)
    manager.remove_connection(1)
    assert peer_db.connected_to == ([conn.address] if told else [])


def test_a_connection_short_of_its_handshake_is_not_told_to_the_table(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1364: `FinalizeNode` asks for `fSuccessfullyConnected` first."""
    conn = a_conn(1, status=P2pConnStatus.Open)
    peer_db = a_peer_db_stub(is_empty=True)
    manager = a_manager(peer_db=peer_db)
    manager.pending_connections[conn.id] = conn
    manager.remove_connection(1)
    assert peer_db.connected_to == []


def test_the_connections_held_at_stop_are_told_to_the_table(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1364: `StopNodes` finalizes every node it still holds."""
    conn = a_conn(1, address=peer_address("5.6.1.1", 1))
    peer_db = a_peer_db_stub(is_empty=True)
    manager = a_manager([conn], peer_db=peer_db, listen=False, max_connections=0)
    manager.start()
    wait_until(manager.loop.is_running)
    manager.stop()
    assert peer_db.connected_to == [conn.address]


def test_removing_a_connection_still_pending_stops_it_too(
    a_manager: AManagerFactory,
) -> None:
    """`remove_connection` also stops a `pending_connections` entry."""
    conn = a_conn(1, status=P2pConnStatus.Open)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    manager.remove_connection(1)
    assert not manager.pending_connections
    assert conn.stopped == [True]


def test_removing_a_pending_connection_discards_its_own_pending_nonce(
    a_manager: AManagerFactory,
) -> None:
    """`remove_connection` clears this connection's nonce out of the set.

    #448: `callbacks.version`'s self-connection check walks
    `pending_outbound_nonces` for exactly as long as the connection that
    drew a nonce is still live and unhandshaken -- a connection dropped
    for any other reason has to leave it too, or a later, unrelated
    connection drawing the same nonce (astronomically unlikely, but not
    what this is testing) would find a stale entry answering for it.
    """
    conn = a_conn(1, status=P2pConnStatus.Open, nonce=7)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    manager.pending_outbound_nonces.add(7)
    manager.remove_connection(1)
    assert not manager.pending_outbound_nonces


def test_removing_a_connection_with_no_nonce_yet_does_not_raise(
    a_manager: AManagerFactory,
) -> None:
    """A connection dropped before `own_version` ran carries no nonce."""
    conn = a_conn(1, status=P2pConnStatus.Open, nonce=None)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    manager.remove_connection(1)
    assert not manager.pending_outbound_nonces


def test_a_promote_racing_remove_connection_waits_for_its_own_two_pops(
    a_manager: AManagerFactory,
) -> None:
    """#358: `promote_connection` waits on a `remove_connection` mid-pop.

    Reached from a real second thread while `remove_connection` is
    still between its own two pops, `promote_connection` waits on
    `_connections_lock` rather than slipping into the gap -- the
    interleaving the issue names (the first pop misses because the
    connection is still pending, `promote_connection` runs whole, the
    second pop misses because promotion already took it) is what this
    rules out.
    """
    conn = a_conn(1, status=P2pConnStatus.Open)
    manager = a_manager()
    manager.pending_connections[1] = conn

    # Set only from the background thread's own `__enter__`, right
    # before it blocks on the real lock -- the main thread is the one
    # already holding it, from inside `remove_connection`'s own first
    # pop below, so this firing is what proves the background thread
    # reached the lock rather than running unguarded ahead of it.
    other_thread_about_to_block = threading.Event()
    real_lock = manager._connections_lock

    class SignallingLock:
        def __enter__(self) -> None:
            if threading.current_thread() is not threading.main_thread():
                other_thread_about_to_block.set()
            real_lock.acquire()

        def __exit__(self, *exc_info: object) -> None:
            real_lock.release()

    manager._connections_lock = cast("Any", SignallingLock())

    promote_thread = threading.Thread(target=manager.promote_connection, args=(1,))

    class HookedConnections(dict[int, Any]):
        @override
        def pop(self, key: int, default: Any = None) -> Any:
            result = dict.pop(self, key, default)
            promote_thread.start()
            # A bound only against a hang: on the unfixed tree
            # `promote_connection` takes no lock at all, so this event
            # is never set and the wait always exhausts its timeout
            # rather than the interleaving ever being confirmed.
            other_thread_about_to_block.wait(timeout=5)
            return result

    manager.connections = HookedConnections(manager.connections)

    manager.remove_connection(1)
    promote_thread.join(timeout=5)

    assert not promote_thread.is_alive()
    assert conn.stopped == [True]
    assert not manager.connections
    assert not manager.pending_connections


def test_discourage_marks_the_host_whatever_the_port(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1078: `discourage` keys the host, not the endpoint, as Core does.

    An inbound peer connects from a port of its own choosing each time,
    so only a key without the port finds it again; the same IPv4 host
    mapped into IPv6 is the same host, and a different one is not.
    """
    manager = a_manager()
    manager.discourage(peer_address("1.2.3.4", 18444))
    assert manager.is_discouraged(peer_address("1.2.3.4", 50000))
    assert manager.is_discouraged(peer_address("::ffff:1.2.3.4", 50001))
    assert not manager.is_discouraged(peer_address("1.2.3.5", 18444))


@pytest.mark.parametrize("host", ["127.0.0.1", "0.1.2.3", "::1", "::ffff:127.0.0.1"])
def test_a_local_host_is_never_discouraged(
    a_manager: AManagerFactory, host: str
) -> None:
    """ISS 1078: Core's `MaybeDiscourageAndDisconnect` spares a local peer.

    Keyed without the port, one local peer discouraged would be every
    local peer discouraged, so only the connection that misbehaved is
    dropped.
    """
    misbehaving = a_conn(0, address=peer_address(host, 18444), inbound=True)
    other = a_conn(1, address=peer_address(host, 50000), inbound=True)
    manager = a_manager([misbehaving, other])
    assert manager.maybe_discourage_and_disconnect(misbehaving) is False
    assert not manager.is_discouraged(peer_address(host, 18444))
    assert misbehaving.stopped == [True]
    assert not other.stopped


def test_discouraging_a_host_drops_every_connection_held_with_it(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1094: Core's `DisconnectNode(CSubNet(addr))` drops the whole host.

    Whatever the port, the kind of connection and whether its handshake
    is done, and no other host's.
    """
    misbehaving = a_conn(0, address=peer_address("1.2.3.4", 50000), inbound=True)
    same_host_inbound = a_conn(1, address=peer_address("1.2.3.4", 50001), inbound=True)
    same_host_manual = a_conn(2, address=peer_address("::ffff:1.2.3.4", 18444))
    same_host_pending = a_conn(
        3,
        address=peer_address("1.2.3.4", 18445),
        status=P2pConnStatus.Open,
        automatic=True,
    )
    other_host = a_conn(4, address=peer_address("1.2.3.5", 50000), inbound=True)
    manager = a_manager([misbehaving, same_host_inbound, same_host_manual, other_host])
    manager.pending_connections[3] = same_host_pending
    assert manager.maybe_discourage_and_disconnect(misbehaving) is True
    assert manager.is_discouraged(peer_address("1.2.3.4", 18444))
    for conn in (misbehaving, same_host_inbound, same_host_manual, same_host_pending):
        assert conn.stopped == [True]
    assert not other_host.stopped


def test_an_automatic_peer_misbehaving_is_discouraged(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1090: a peer this node drew and dialled itself is punished."""
    misbehaving = a_conn(0, automatic=True)
    manager = a_manager([misbehaving])
    assert manager.maybe_discourage_and_disconnect(misbehaving) is True
    assert manager.is_discouraged(misbehaving.address)
    assert misbehaving.stopped == [True]


def test_a_manual_peer_is_never_discouraged(a_manager: AManagerFactory) -> None:
    """ISS 1139: Core's `MaybeDiscourageAndDisconnect` spares a manual peer.

    "We never disconnect or discourage manual peers for bad behavior":
    neither the connection nor anything else held with the host is
    dropped.
    """
    misbehaving = a_conn(0, inbound=False, automatic=False)
    other = a_conn(1, address=peer_address("1.2.3.4", 50000), inbound=True)
    manager = a_manager([misbehaving, other])
    assert manager.maybe_discourage_and_disconnect(misbehaving) is False
    assert not manager.is_discouraged(misbehaving.address)
    assert not misbehaving.stopped
    assert not other.stopped


def test_the_discouraged_record_is_sized_as_core_s(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1851: Core's `{50000, 0.000001}` filter.

    The figures are what Core's own filter printed for those parameters, in
    `tests/unit/_data/core_rolling_bloom_runs.txt`.
    """
    bloom = a_manager()._discouraged
    assert (bloom._lane_bytes // 8, bloom._per_generation, bloom._size) == (
        20,
        25_000,
        67_396,
    )


def test_a_host_the_filter_wrongly_finds_is_discouraged(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1851: a false positive of `m_discouraged` is a discouraged host."""
    manager = a_manager()
    discouraged = peer_address("1.2.3.4", 18444)
    manager._discouraged = a_small_filter(host_key(discouraged))
    hosts = (peer_address(f"10.0.{i // 256}.{i % 256}", 18444) for i in range(2000))
    never = next(host for host in hosts if manager.is_discouraged(host))
    assert never != discouraged
    assert manager.is_discouraged(discouraged)


def test_add_pending_outbound_nonce_makes_it_visible_to_is_self_connect_nonce(
    a_manager: AManagerFactory,
) -> None:
    """A nonce recorded by one is found by the other, on the same manager."""
    manager = a_manager()
    manager.add_pending_outbound_nonce(7)
    assert manager.pending_outbound_nonces == {7}
    assert manager.is_self_connect_nonce(7)


def test_is_self_connect_nonce_is_false_for_one_never_added(
    a_manager: AManagerFactory,
) -> None:
    """A nonce nobody drew answers `False`, not a `KeyError`."""
    manager = a_manager()
    assert not manager.is_self_connect_nonce(7)


def test_promoting_a_connection_moves_it_into_connections(
    a_manager: AManagerFactory,
) -> None:
    """`promote_connection` moves a pending connection into `connections`."""
    conn = a_conn(1, status=P2pConnStatus.Open)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    manager.promote_connection(1)
    assert list(manager.connections) == [1]
    assert not manager.pending_connections


def test_promoting_a_connection_that_is_not_pending_changes_nothing(
    a_manager: AManagerFactory,
) -> None:
    """`promote_connection` on an id nobody is waiting on does nothing."""
    manager = a_manager()
    manager.promote_connection(99)
    assert not manager.connections
    assert not manager.pending_connections


def test_promoting_a_connection_discards_its_own_pending_nonce(
    a_manager: AManagerFactory,
) -> None:
    """A connection past its own `verack` no longer needs checking against.

    #448: `pending_outbound_nonces` holds a nonce only for as long as the
    connection that drew it is still short of `verack` -- successfully
    connected is exactly the state it stops standing for.
    """
    conn = a_conn(1, status=P2pConnStatus.Open, nonce=7)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    manager.pending_outbound_nonces.add(7)
    manager.promote_connection(1)
    assert not manager.pending_outbound_nonces


def test_a_peer_that_cannot_be_dialled_is_not_kept(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `dial` that comes back with nothing leaves no connection behind.

    Asserted on the message and not only on the branch running: the
    whole point of this line is that a one-shot `connect` must not lose
    its dial with nothing in `debug.log` naming it (issue #1020), so a
    test that exercises it without reading it would keep passing if the
    line went silent. `caplog` cannot see this logger -- `#587`, and
    `Node.logger` never reaching `logging.getLogger` -- so this reads it
    the way `create_connection`'s own log line is read above.
    """
    logged, info = log_recorder()

    async def never_connects(address: NetworkAddressV2) -> None:
        return None

    monkeypatch.setattr(manager_module, "dial", never_connects)
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "info", info)
    asyncio.run(manager.async_connect(peer_address("1.2.3.4", 18444)))
    assert not manager.connections
    assert not manager.pending_connections
    assert logged == ["Dial to 1.2.3.4:18444 did not come up"]


def test_a_connection_that_has_closed_is_let_go_of(a_manager: AManagerFactory) -> None:
    """One pass of the housekeeping loop drops a connection already `Closed`."""
    conn = a_conn(1, status=P2pConnStatus.Closed)
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert not manager.connections


def test_a_closed_connection_due_a_ping_is_not_pinged(
    a_manager: AManagerFactory,
) -> None:
    """#435: removal does not fall through into the ping check below it.

    A connection `Closed` and due a ping at once is removed by the first
    check and not, still the loop variable, pinged by the second:
    `send_ping` would run on a connection already out of both tables.
    """
    conn = a_conn(1, status=P2pConnStatus.Closed, ping_start=time.time() - 200)
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert not manager.connections
    assert conn.sent == []


# Core's `PING_INTERVAL` and `TIMEOUT_INTERVAL`, which `_keep_alive`
# applies, and `DEFAULT_PEER_CONNECT_TIMEOUT`, before which it drops none
PING_INTERVAL = 120
TIMEOUT_INTERVAL = 1200
PEER_CONNECT_TIMEOUT = 60


def connected_an_hour_ago() -> int:
    """Return a `connected_time` an hour back, past `PEER_CONNECT_TIMEOUT`."""
    return int(time.time()) - 3600


@pytest.mark.parametrize(
    ("since_ping", "pinged"),
    [(PING_INTERVAL + 10, True), (PING_INTERVAL - 10, False)],
)
def test_an_active_peer_is_pinged_every_ping_interval(
    a_manager: AManagerFactory, since_ping: int, *, pinged: bool
) -> None:
    """ISS 1768: an active peer is pinged two minutes after its last ping."""
    conn = a_conn(1, ping_start=time.time() - since_ping)
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert conn.sent == (["ping"] if pinged else [])
    assert list(manager.connections) == [1]


@pytest.mark.parametrize(
    ("overdue", "dropped"),
    [(TIMEOUT_INTERVAL + 10, True), (TIMEOUT_INTERVAL - 10, False)],
)
def test_a_peer_that_never_answers_a_ping_is_dropped_after_the_timeout_interval(
    a_manager: AManagerFactory, overdue: int, *, dropped: bool
) -> None:
    """ISS 1768: Core waits twenty minutes for a `pong`, not two.

    The peer keeps sending and being sent to, so only the `pong` is overdue.
    """
    sent_at = time.time() - overdue
    conn = a_conn(1, ping_start=sent_at, connected_time=connected_an_hour_ago())
    conn.ping_sent = sent_at
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert (1 not in manager.connections) is dropped
    assert conn.sent == []


def test_a_peer_sending_one_block_slowly_is_kept_without_a_pong(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1768: a peer serving a block for five minutes keeps its slot.

    The ping went out five minutes ago, queued behind the block this node
    asked for, and its `pong` follows the block. The peer was last heard
    from two minutes ago, and no second ping is sent.
    """
    sent_at = time.time() - 300
    conn = a_conn(1, last_receive=time.time() - 130, ping_start=sent_at)
    conn.last_send = time.time()
    conn.ping_sent = sent_at
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert list(manager.connections) == [1]
    assert conn.sent == []


@pytest.mark.parametrize("side", ["last_receive", "last_send"])
@pytest.mark.parametrize(
    ("quiet", "dropped"),
    [(TIMEOUT_INTERVAL + 10, True), (TIMEOUT_INTERVAL - 10, False)],
)
def test_a_peer_with_nothing_received_or_sent_for_the_timeout_interval_is_dropped(
    a_manager: AManagerFactory, side: str, quiet: int, *, dropped: bool
) -> None:
    """ISS 1768: `InactivityCheck` drops on either direction's silence."""
    conn = a_conn(1, connected_time=connected_an_hour_ago())
    setattr(conn, side, time.time() - quiet)
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert (1 not in manager.connections) is dropped


def test_a_peer_at_bip31_or_below_is_pinged_without_a_pong_to_wait_for(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1180, ISS 1204, ISS 1768: a nonceless ping, and no `pong` awaited.

    It is sent a ping every `PING_INTERVAL` and owes no `pong`. The first
    pass stamps `ping_start`, so a second pass sends no second ping. Only
    silence, or a pause that lasts, drops it.
    """
    pinged = a_conn(1, ping_start=time.time() - PING_INTERVAL - 10, protocol=60000)
    silent = a_conn(
        2,
        last_receive=time.time() - TIMEOUT_INTERVAL - 10,
        protocol=60000,
        connected_time=connected_an_hour_ago(),
    )
    manager = a_manager([pinged, silent])
    asyncio.run(one_pass(manager))
    asyncio.run(one_pass(manager))
    assert pinged.sent == ["ping"]
    assert list(manager.connections) == [1]


@pytest.mark.parametrize(
    ("paused", "dropped"),
    [(TIMEOUT_INTERVAL + 10, True), (TIMEOUT_INTERVAL - 10, False)],
)
def test_a_peer_paused_for_the_timeout_interval_is_dropped(
    a_manager: AManagerFactory, paused: int, *, dropped: bool
) -> None:
    """ISS 2112: `InactivityCheck` drops a peer whose send buffer stays full.

    The peer is at `BIP0031_VERSION`, so it owes no `pong`, and it is heard
    from and takes octets, so only the pause can drop it.
    """
    conn = a_conn(1, protocol=BIP0031_VERSION, connected_time=connected_an_hour_ago())
    conn.pause_send = True
    conn.pause_send_since = time.time() - paused
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert (1 not in manager.connections) is dropped


def test_a_peer_that_unpaused_in_time_is_kept(a_manager: AManagerFactory) -> None:
    """ISS 2112: a pause that has ended is not timed, however old its start."""
    conn = a_conn(1, protocol=BIP0031_VERSION)
    conn.pause_send_since = time.time() - TIMEOUT_INTERVAL - 10
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert list(manager.connections) == [1]


def stamp_under_a_set_back_clock(conn: Any, stamp: str) -> None:
    """Stamp `conn`'s `stamp` sixty days back, as a mock time would.

    `ping_sent` and `pause_send_since` stand for a ping sent, or a pause
    begun, while the clock was held there. `last_receive` and `last_send`
    are stamped there by any message.
    """
    clock_module.set_mock_time(int(time.time()) - 60 * 24 * 3600)
    setattr(conn, stamp, clock_module.now())
    match stamp:
        case "pause_send_since":
            conn.pause_send = True
        case "ping_sent":
            conn.ping_start = conn.ping_sent
        case _:
            # `last_receive` and `last_send` need nothing more
            pass
    clock_module.set_mock_time(0)


@pytest.mark.parametrize(
    "stamp", ["last_receive", "last_send", "ping_sent", "pause_send_since"]
)
@pytest.mark.parametrize(
    "kind",
    [
        {"inbound": True},
        {"automatic": True},
        {},
    ],
    ids=["inbound", "automatic", "manual"],
)
def test_a_peer_connected_under_a_minute_ago_outlives_a_mock_time_set_back(
    a_manager: AManagerFactory, stamp: str, kind: dict[str, Any]
) -> None:
    """ISS 2164: no check runs until `PEER_CONNECT_TIMEOUT` has passed.

    The peer connected just now. A stamp taken while the mock time was
    sixty days back is that old once the clock is released, which drops
    the peer at once without the grace. Core's
    `ShouldRunInactivityChecks` keeps it, whatever kind of connection it
    is.
    """
    conn = a_conn(1, **kind)
    stamp_under_a_set_back_clock(conn, stamp)
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert list(manager.connections) == [1]


def test_a_pending_connection_outlives_a_mock_time_set_back(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2164: the handshake timeout waits out the same grace."""
    conn = a_conn(1, status=P2pConnStatus.Open)
    stamp_under_a_set_back_clock(conn, "last_receive")
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    asyncio.run(one_pass(manager))
    assert list(manager.pending_connections) == [1]


@pytest.mark.parametrize("pending", [False, True], ids=["connected", "pending"])
@pytest.mark.parametrize(
    ("since_connected", "dropped"),
    [(PEER_CONNECT_TIMEOUT, False), (PEER_CONNECT_TIMEOUT + 1, True)],
)
def test_the_checks_start_once_the_connect_timeout_is_past_on_the_mock_clock(
    a_manager: AManagerFactory, since_connected: int, *, pending: bool, dropped: bool
) -> None:
    """ISS 2164: `m_connected + m_peer_connect_timeout < now`, mocked.

    The mock time is set forward, past `TIMEOUT_INTERVAL` of silence, while
    the system clock says the peer connected just now. Core reads both
    ends off `NodeClock`, so the mock time decides. Exactly
    `PEER_CONNECT_TIMEOUT` after connecting is not yet past it, as Core's
    `<` says.
    """
    connected = int(time.time())
    conn = a_conn(
        1,
        status=P2pConnStatus.Open if pending else P2pConnStatus.Connected,
        connected_time=connected,
        last_receive=connected - TIMEOUT_INTERVAL,
    )
    clock_module.set_mock_time(connected + since_connected)
    manager = a_manager([] if pending else [conn])
    if pending:
        manager.pending_connections[conn.id] = conn
    asyncio.run(one_pass(manager))
    held = manager.pending_connections if pending else manager.connections
    assert (conn.id not in held) is dropped


def test_an_addr_fetch_connection_is_dropped_once_its_timeout_passes(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1284: `_ADDR_FETCH_TIMEOUT` drops an addr-fetch peer either way.

    Recently heard from, unlike every other connection this timeout
    would otherwise leave alone: Core's own bound is from
    `m_connected`, not from the last message.
    """
    bound = manager_module._ADDR_FETCH_TIMEOUT
    conn = a_conn(1, connected_time=int(time.time()) - bound - 1, addr_fetch=True)
    manager = a_manager([conn])
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    asyncio.run(one_pass(manager))
    assert not manager.connections
    assert logged == [("net", "addrfetch connection timeout, disconnecting peer=1")]


def test_an_addr_fetch_connection_survives_short_of_its_timeout(
    a_manager: AManagerFactory,
) -> None:
    """The negative half of the test above: short of the bound, it stays."""
    bound = manager_module._ADDR_FETCH_TIMEOUT
    conn = a_conn(1, connected_time=int(time.time()) - bound + 30, addr_fetch=True)
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert list(manager.connections) == [1]


def test_a_pong_landing_between_the_idle_check_and_its_reread_does_not_drop_the_peer(
    a_manager: AManagerFactory,
) -> None:
    """#357's first interleaving: a `pong` between two rereads of `ping_sent`.

    `_prune_stale_connections` reading `conn.ping_sent` twice -- once
    for `if not conn.ping_sent` and again for an `elif` right after --
    would let a `callbacks.pong` on the other thread clearing it to 0
    between the two reads make a just-cleared `ping_sent` read as an
    overdue pong, dropping a peer that has just answered its ping.

    Driven deterministically rather than by timing an actual thread: a
    `ping_sent` that answers a recent timestamp on its first read and 0 -- what
    a pong's own clear would leave behind -- on any read after that stands in
    for the interleaving without needing one.
    """
    reads = iter([time.time(), 0])

    class ConnDouble:
        id = 1
        status = P2pConnStatus.Connected
        address = peer_address("1.2.3.4", 18444)
        last_receive = time.time()
        last_send = time.time()
        ping_start = time.time() - 200
        connected_time = connected_an_hour_ago()
        pause_send = False
        relay_tx = True
        feefilter = 0
        automatic = False
        addr_fetch = False
        # read by `_automatic_outbound_locked`'s own `not conn.inbound`
        # guard, reached from `manage_connections`'s `_maybe_dial_more_peers`
        # call in the same pass this test drives
        inbound = False
        version_message = SimpleNamespace(version=PROTOCOL_VERSION)
        addr_relay_enabled = False
        stats = PeerStats(bytes_sent=1, bytes_recv=1)

        @property
        def ping_sent(self) -> float:
            return next(reads)

    conn = ConnDouble()
    manager = a_manager([cast("Any", conn)])
    asyncio.run(one_pass(manager))
    # neither branch below the single read fires: `send_ping` and
    # `stop` are not even defined on this double, so either firing
    # would end the test on an `AttributeError` rather than on this
    # assertion
    assert list(manager.connections) == [1]


def test_a_pending_connection_that_has_closed_is_let_go_of(
    a_manager: AManagerFactory,
) -> None:
    """One pass drops a `pending_connections` entry already `Closed`, too."""
    conn = a_conn(1, status=P2pConnStatus.Closed)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    asyncio.run(one_pass(manager))
    assert not manager.pending_connections


def test_a_pending_connection_gone_quiet_is_dropped_without_a_ping(
    a_manager: AManagerFactory,
) -> None:
    """An idle connection still mid-handshake is dropped, never pinged.

    `ping` is as much a message the handshake has to clear before it
    is sent as `inv`/`tx` is, so a connection stuck short of `verack`
    is dropped rather than pinged and given a second window.
    """
    conn = a_conn(
        1,
        status=P2pConnStatus.Open,
        last_receive=time.time() - 200,
        connected_time=int(time.time()) - 200,
    )
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    asyncio.run(one_pass(manager))
    assert not manager.pending_connections
    assert conn.sent == []


@pytest.mark.parametrize(("age", "dropped"), [(62, True), (58, False)])
def test_a_pending_connection_is_dropped_a_minute_after_connecting(
    a_manager: AManagerFactory, age: int, *, dropped: bool
) -> None:
    """ISS 1169: Core's `InactivityCheck`, past `DEFAULT_PEER_CONNECT_TIMEOUT`.

    Core drops a connection not yet `fSuccessfullyConnected` once sixty
    seconds have passed since it connected, whatever it has sent: the
    peer here sent something just now. Two seconds short is the control.
    """
    conn = a_conn(1, status=P2pConnStatus.Open, connected_time=int(time.time()) - age)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    asyncio.run(one_pass(manager))
    assert (conn.id not in manager.pending_connections) is dropped
    assert conn.sent == []


def test_a_connected_peer_outlives_the_handshake_timeout(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1169: the timeout is the handshake's, not the connection's."""
    conn = a_conn(1, connected_time=int(time.time()) - 600)
    manager = a_manager([conn])
    asyncio.run(one_pass(manager))
    assert conn.id in manager.connections


# A mock time the drops below are timed against, so the seconds each line
# prints are exact
DROP_TIME = 2_000_000_000


@pytest.mark.parametrize(
    ("fields", "line"),
    [
        (
            {"last_send": DROP_TIME - 1300.75},
            "socket sending timeout: 1300s, disconnecting peer=1",
        ),
        (
            {"last_receive": DROP_TIME - 1300.75},
            "socket receive timeout: 1300s, disconnecting peer=1",
        ),
        (
            {"pause_send": True, "pause_send_since": DROP_TIME - 1300.75},
            "send buffer full for 1300s, disconnecting peer=1",
        ),
        (
            {"ping_sent": DROP_TIME - 1300.5},
            "ping timeout: 1300.500000s, disconnecting peer=1",
        ),
        (
            {"last_send": DROP_TIME - 1300, "ping_sent": DROP_TIME - 1300},
            "socket sending timeout: 1300s, disconnecting peer=1",
        ),
        (
            {"last_send": DROP_TIME - 1300, "last_receive": DROP_TIME - 1300},
            "socket sending timeout: 1300s, disconnecting peer=1",
        ),
        (
            {
                "last_receive": DROP_TIME - 1300,
                "pause_send": True,
                "pause_send_since": DROP_TIME - 1300,
            },
            "socket receive timeout: 1300s, disconnecting peer=1",
        ),
        (
            {"stats": PeerStats()},
            (
                "socket no message in first 60 seconds, never received from peer,"
                " never sent to peer, disconnecting peer=1"
            ),
        ),
    ],
    ids=[
        "sending",
        "receive",
        "paused",
        "ping",
        "sending-and-ping",
        "sending-and-receive",
        "receive-and-paused",
        "no-octets",
    ],
)
def test_each_inactivity_drop_logs_cores_net_line(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    fields: dict[str, Any],
    line: str,
) -> None:
    """ISS 2369: `_keep_alive` logs Core's `-debug=net` line for each drop.

    `CConnman::InactivityCheck` and `MaybeSendPing` (`src/net.cpp` and
    `src/net_processing.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag): whole seconds, cut, for the first three, and `%f` for the
    `pong`. Where two checks hold, the line is the one Core checks first,
    and a send is checked before a `pong`. A connected peer that has no
    octet either way is dropped too, as Core drops one.
    """
    clock_module.set_mock_time(DROP_TIME)
    conn = a_conn(
        1,
        last_receive=DROP_TIME,
        last_send=DROP_TIME,
        ping_start=DROP_TIME,
        connected_time=DROP_TIME - 3600,
    )
    for name, value in fields.items():
        setattr(conn, name, value)
    manager = a_manager([conn])
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    asyncio.run(one_pass(manager))
    assert 1 not in manager.connections
    assert logged == [("net", line)]


@pytest.mark.parametrize(
    ("stats", "transport_type", "fields", "line"),
    [
        (
            PeerStats(),
            TransportProtocolType.V1,
            {},
            (
                "socket no message in first 60 seconds, never received from peer,"
                " never sent to peer, disconnecting peer=1"
            ),
        ),
        (
            PeerStats(),
            TransportProtocolType.V1,
            {"last_send": DROP_TIME - 1300},
            (
                "socket no message in first 60 seconds, never received from peer,"
                " never sent to peer, disconnecting peer=1"
            ),
        ),
        (
            PeerStats(bytes_sent=1),
            TransportProtocolType.V1,
            {},
            (
                "socket no message in first 60 seconds, never received from peer,"
                " disconnecting peer=1"
            ),
        ),
        (
            PeerStats(bytes_recv=1),
            TransportProtocolType.DETECTING,
            {},
            (
                "socket no message in first 60 seconds, never sent to peer,"
                " disconnecting peer=1"
            ),
        ),
        (
            PeerStats(bytes_sent=1, bytes_recv=1),
            TransportProtocolType.V1,
            {"last_receive": DROP_TIME - 1300},
            "socket receive timeout: 1300s, disconnecting peer=1",
        ),
        (
            PeerStats(bytes_sent=1, bytes_recv=1),
            TransportProtocolType.V1,
            {},
            "version handshake timeout, disconnecting peer=1",
        ),
        (
            PeerStats(bytes_sent=1, bytes_recv=1),
            TransportProtocolType.DETECTING,
            {},
            "V2 handshake timeout, disconnecting peer=1",
        ),
    ],
    ids=[
        "silent",
        "silent-and-sending",
        "never-heard",
        "never-sent",
        "receive",
        "version",
        "v2",
    ],
)
def test_each_handshake_drop_logs_cores_net_line(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stats: PeerStats,
    transport_type: TransportProtocolType,
    fields: dict[str, Any],
    line: str,
) -> None:
    """ISS 2369: a pending connection's drop logs Core's `-debug=net` line.

    `CConnman::InactivityCheck` (`src/net.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag), in its order: no octet
    either way first, then the timeouts, then the handshake itself, `V2`
    while the transport is still `DETECTING`.
    """
    clock_module.set_mock_time(DROP_TIME)
    conn = a_conn(
        1,
        status=P2pConnStatus.Open,
        last_receive=DROP_TIME,
        last_send=DROP_TIME,
        connected_time=DROP_TIME - PEER_CONNECT_TIMEOUT - 1,
    )
    conn.stats = stats
    conn.transport.get_info = lambda: TransportInfo(transport_type)
    for name, value in fields.items():
        setattr(conn, name, value)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    asyncio.run(one_pass(manager))
    assert not manager.pending_connections
    assert logged == [("net", line)]


async def _dial_call_count_over(manager: P2pManager, real_seconds: float) -> int:
    """Run `manage_connections` as one continuous task for `real_seconds`.

    Real time, not `time.time()` faked: `manage_connections`'s own
    `asyncio.sleep(0.1)` paces this for real, which is what lets a
    single run answer both "well inside the interval" and "past it" at
    different points along its own real elapsed time, unlike `one_pass`
    -- a fresh task each call, `_arm_dial_loop` resetting `_last_dial_pass`
    every time, is deliberately not what this is testing: #1379 is about
    passes inside *one* standing loop, not about separate calls.
    """
    calls = 0

    async def counting() -> None:
        nonlocal calls
        calls += 1

    manager._maybe_dial_more_peers = counting  # type: ignore[method-assign]
    task = asyncio.ensure_future(manager.manage_connections())
    await asyncio.sleep(real_seconds)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    return calls


def test_the_first_dial_pass_waits_out_its_interval_like_every_later_one(
    a_manager: AManagerFactory,
) -> None:
    """#1379: even the very first dial pass waits a full 0.5s, not 0.1s.

    Core's own `ThreadOpenConnections` sleeps its full 500ms ahead of
    "Choose an address to connect to" once a pass, with no earlier exit
    from its `while` loop skipping that sleep on the very first
    iteration (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag) -- so `_last_dial_pass` starts anchored at `_arm_dial_loop`'s
    own "now" rather than at `0.0`, and 0.2s real elapsed, well under
    the interval, is not enough for even one pass to be due. Without
    the gate this loop's own 0.1s sleep would have let up to two dial
    passes happen by 0.2s real time.
    """
    manager = a_manager()
    assert asyncio.run(_dial_call_count_over(manager, 0.2)) == 0


def test_the_automatic_dial_pass_fires_once_its_first_interval_elapses(
    a_manager: AManagerFactory,
) -> None:
    """The first dial pass runs once real time crosses the interval.

    0.65s real, past the 0.5s interval and a couple of
    `manage_connections`'s own 0.1s ticks beyond it, so the loop has had
    more than one chance to notice and take its first pass, and not yet
    enough real time for a second.
    """
    manager = a_manager()
    assert asyncio.run(_dial_call_count_over(manager, 0.65)) == 1


def test_the_automatic_dial_pass_repeats_once_its_interval_passes_again(
    a_manager: AManagerFactory,
) -> None:
    """A second dial pass runs once real time crosses the interval twice.

    1.2s real, past both the first interval (~0.5s) and the second
    (~1.0s), with margin for `manage_connections`'s own 0.1s ticks and
    scheduler jitter, so the loop has had more than one chance to notice
    and take each of its first two passes.
    """
    manager = a_manager()
    assert asyncio.run(_dial_call_count_over(manager, 1.2)) == 2


@pytest.mark.parametrize("mocked", [1_700_000_000, 1_296_688_602, 100])
def test_a_held_or_set_back_mock_time_leaves_the_scheduled_work_running(
    a_manager: AManagerFactory, mocked: int
) -> None:
    """The dial pass and the ban dump run on the steady clock, as Core's do.

    Core runs them on `m_interrupt_net->sleep_for(500ms)` and its
    scheduler, neither of which `setmocktime` moves. A mock time held
    still, or set back before the manager started, must not stop them.
    """
    clock_module.set_mock_time(mocked)
    manager = a_manager()
    dumps: list[None] = []
    manager.ban_man = cast("Any", SimpleNamespace(dump=lambda: dumps.append(None)))
    manager._last_ban_dump = time.monotonic() - DUMP_BANS_INTERVAL
    assert asyncio.run(_dial_call_count_over(manager, 1.2)) == 2
    assert dumps


def test_a_pending_connection_still_within_the_window_is_left_alone(
    a_manager: AManagerFactory,
) -> None:
    """A pending connection heard from recently is neither pinged nor cut."""
    conn = a_conn(1, status=P2pConnStatus.Open)
    manager = a_manager()
    manager.pending_connections[conn.id] = conn
    asyncio.run(one_pass(manager))
    assert list(manager.pending_connections) == [1]
    assert conn.sent == []


def test_a_pending_connection_also_counts_toward_the_connection_target(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection still pending counts toward the target, so no second dial.

    One already pending fills the one-peer target `max_connections=1`
    leaves: reaching for a second would raise into the housekeeping
    loop's own handler, so a quiet log is the assertion that it did not.
    """
    conn = a_conn(1, status=P2pConnStatus.Open, automatic=True)
    peer_db = a_peer_db_stub(is_empty=False, random_address=refuses_to_be_asked)
    manager = a_manager(peer_db=peer_db, max_connections=1)
    manager.pending_connections[conn.id] = conn
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(one_pass(manager))
    assert not logged


def test_an_address_already_connected_to_is_not_dialled_again(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A peer already in `connections` is skipped, not redrawn and redialled.

    An onion address, which this node cannot dial: reaching for it
    would raise into the housekeeping loop's own handler, so a quiet
    log is the assertion that the manager never reached it.
    """
    onion = NetworkAddressV2(
        0, SEEDS_SERVICE_FLAGS, BIP155Network.TORV3, b"\x11" * 32, 8333
    )
    conn = a_conn(1, address=onion)
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: onion)
    manager = a_manager([conn], peer_db=peer_db)
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(one_pass(manager))
    assert not logged
    assert list(manager.connections) == [1]


def test_a_discouraged_address_is_not_dialled_again(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A discouraged endpoint is skipped without ever reaching a real dial.

    Issue #283: an onion address, the same way the already-connected
    sibling test above proves a skip -- reaching the real `dial` would
    raise on a network this node cannot open a socket for, straight
    into the same quiet-log assertion.
    """
    onion = NetworkAddressV2(
        0, SEEDS_SERVICE_FLAGS, BIP155Network.TORV3, b"\x11" * 32, 8333
    )
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: onion)
    manager = a_manager(peer_db=peer_db)
    manager.discourage(onion)
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(one_pass(manager))
    assert not logged
    assert not manager.connections
    assert not manager.pending_connections


def test_a_connected_peer_drawn_with_a_different_timestamp_is_not_redialled(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A peer drawn back with a different timestamp is still not redialled.

    #70/#71: `callbacks.version` records the peer at a live timestamp and
    with its handshake's own services, so the row `PeerDB.random_address`
    can draw back is never equal, field for field, to the Connection's
    own address: the manager compares by `host_key`, or a peer already
    connected to is dialled a second time.
    An onion address the same way the sibling tests above use one: `not
    in already_connected` regressing to raw equality would reach the
    real `dial`, which raises on a network this node cannot open a
    socket for, straight into the same quiet-log assertion those use.
    """
    onion = NetworkAddressV2(
        0, SEEDS_SERVICE_FLAGS, BIP155Network.TORV3, b"\x11" * 32, 8333
    )
    conn = a_conn(1, address=onion)
    gossiped = NetworkAddressV2(
        int(time.time()),
        SEEDS_SERVICE_FLAGS,
        BIP155Network.TORV3,
        b"\x11" * 32,
        8333,
    )
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: gossiped)
    manager = a_manager([conn], peer_db=peer_db)
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(one_pass(manager))
    assert not logged
    assert list(manager.connections) == [1]


def test_a_pending_connection_s_address_is_not_dialled_again_either(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A peer still mid-handshake counts as already connected too, for dialling.

    The same skip checked above against `connections` is checked here
    against `pending_connections` instead.
    """
    onion = NetworkAddressV2(
        0, SEEDS_SERVICE_FLAGS, BIP155Network.TORV3, b"\x11" * 32, 8333
    )
    conn = a_conn(1, status=P2pConnStatus.Open, address=onion)
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: onion)
    manager = a_manager(peer_db=peer_db)
    manager.pending_connections[conn.id] = conn
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(one_pass(manager))
    assert not logged
    assert list(manager.pending_connections) == [1]


def test_a_promote_racing_the_snapshot_still_counts_as_already_connected(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#355: a `promote_connection` racing the connected count is still counted.

    `_maybe_dial_more_peers` reads `connections` and `pending_connections` under
    `_connections_lock`, so a `promote_connection` racing from a real second
    thread cannot land between the two reads and go uncounted by both -- which
    is what would let this pass redial a peer whose handshake just completed.
    """
    address = a_full_node("1.2.3.4", 18444)
    conn = a_conn(1, status=P2pConnStatus.Open, address=address)
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: address)
    manager = a_manager(peer_db=peer_db)
    manager.pending_connections[1] = conn

    # Set only from the background thread's own `__enter__`, right
    # before it blocks on the real lock -- the main thread is the one
    # already holding it, from inside the snapshot below, so this
    # firing is what proves the background thread reached the lock
    # rather than running unguarded ahead of it.
    other_thread_about_to_block = threading.Event()
    real_lock = manager._connections_lock

    class SignallingLock:
        def __enter__(self) -> None:
            if threading.current_thread() is not threading.main_thread():
                other_thread_about_to_block.set()
            real_lock.acquire()

        def __exit__(self, *exc_info: object) -> None:
            real_lock.release()

    manager._connections_lock = cast("Any", SignallingLock())

    promote_thread = threading.Thread(target=manager.promote_connection, args=(1,))

    values_calls: list[None] = []

    class HookedPending(dict[int, Any]):
        @override
        def values(self) -> Any:
            # called twice, first from the count and then from the
            # snapshot below: the second call is the one to race
            result = dict.values(self)
            values_calls.append(None)
            if len(values_calls) < 2:
                return result
            promote_thread.start()
            # A bound only against a hang: on the unfixed tree
            # `promote_connection` takes no lock at all, so this
            # event is never set and the wait always exhausts its
            # timeout rather than the interleaving ever being
            # confirmed.
            other_thread_about_to_block.wait(timeout=5)
            return result

    manager.pending_connections = HookedPending(manager.pending_connections)

    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(manager._maybe_dial_more_peers())
    promote_thread.join(timeout=5)

    assert not promote_thread.is_alive()
    assert not logged
    assert list(manager.connections) == [1]
    assert not manager.pending_connections


def test_a_promote_racing_the_count_does_not_dial_past_the_target(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#367: a promote racing the peer count must not dial past the target.

    `_maybe_dial_more_peers` reads `live` under `_connections_lock` too, not
    only the snapshot below it -- a `promote_connection` racing between two
    unlocked reads could undercount a node that already has enough
    peers, one reading `connections` before the write and the other reading
    `pending_connections` after the pop, and this pass would then dial past the
    target it was told to stop at.
    """
    onion = NetworkAddressV2(
        0, SEEDS_SERVICE_FLAGS, BIP155Network.TORV3, b"\x11" * 32, 8333
    )
    conn = a_conn(1, status=P2pConnStatus.Open, automatic=True)
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: onion)
    manager = a_manager(peer_db=peer_db, max_connections=1)
    manager.pending_connections[1] = conn

    promote_done = threading.Event()

    def promote_and_signal() -> None:
        manager.promote_connection(1)
        promote_done.set()

    promote_thread = threading.Thread(target=promote_and_signal)

    class HookedPending(dict[int, Any]):
        @override
        def values(self) -> Any:
            # called exactly once, from the count below -- the
            # snapshot's own call further down is never reached once
            # the count answers on its own
            promote_thread.start()
            # Not a race, on either side: `promote_connection` takes
            # the same lock this count is read under, so on the fixed
            # tree it cannot finish inside this wait whatever the
            # timeout is -- a `threading.Lock` already held by this
            # method admits no second entrant, ever, not merely a slow
            # one. On the unfixed tree nothing here contends that lock
            # at all, and a pop and a dict write finish well inside it.
            promote_done.wait(timeout=1)
            return dict.values(self)

    manager.pending_connections = HookedPending(manager.pending_connections)

    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(manager._maybe_dial_more_peers())
    promote_thread.join(timeout=5)

    assert not promote_thread.is_alive()
    assert not logged
    assert list(manager.connections) == [1]
    assert not manager.pending_connections


def test_a_dial_that_comes_back_with_nothing_adds_no_connection(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dial from the housekeeping loop that fails adds no connection."""

    async def comes_back_with_nothing(address: NetworkAddressV2) -> None:
        return None

    monkeypatch.setattr(manager_module, "dial", comes_back_with_nothing)
    peer_db = a_peer_db_stub(
        is_empty=False,
        random_address=lambda: a_full_node("5.6.7.8", 18444),
    )
    manager = a_manager(peer_db=peer_db)
    asyncio.run(one_pass(manager))
    assert not manager.connections
    assert not manager.pending_connections


_ONION = NetworkAddressV2(0, 0, BIP155Network.TORV3, b"\x11" * 32, 8333)


@pytest.mark.parametrize(
    ("held", "drawn", "dials"),
    [
        pytest.param(
            a_conn(1, automatic=True, address=peer_address("1.2.3.4", 8333)),
            a_full_node("1.2.200.200", 18444),
            False,
            id="automatic-same-16",
        ),
        pytest.param(
            a_conn(1, automatic=True, address=peer_address("1.2.3.4", 8333)),
            a_full_node("1.3.3.4", 8333),
            True,
            id="automatic-other-16",
        ),
        pytest.param(
            a_conn(1, address=peer_address("1.2.3.4", 8333)),
            a_full_node("1.2.200.200", 18444),
            False,
            id="addnode-same-16",
        ),
        pytest.param(
            a_conn(1, status=P2pConnStatus.Open, automatic=True),
            a_full_node("1.2.200.200", 18444),
            False,
            id="pending-same-16",
        ),
        pytest.param(
            a_conn(1, inbound=True, address=peer_address("1.2.3.4", 8333)),
            a_full_node("1.2.200.200", 18444),
            True,
            id="inbound-same-16",
        ),
        pytest.param(
            a_conn(1, address=peer_address("2001:db9:1::1", 8333)),
            a_full_node("2001:db9:2::2", 8333),
            False,
            id="ipv6-same-32",
        ),
        pytest.param(
            a_conn(1, address=peer_address("::ffff:1.2.3.4", 8333)),
            a_full_node("1.2.200.200", 18444),
            False,
            id="mapped-ipv4-same-16",
        ),
        pytest.param(
            a_conn(1, automatic=True, address=_ONION),
            a_full_node("1.2.200.200", 18444),
            True,
            id="onion-held",
        ),
    ],
)
def test_an_outbound_peer_s_network_group_is_not_dialled_again(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    held: Any,
    drawn: NetworkAddressV2,
    *,
    dials: bool,
) -> None:
    """ISS 1098: one outbound peer per network group, as Core keeps them.

    `CConnman::ThreadOpenConnections` skips a drawn address whose
    `GetGroup` a manual, full-relay or block-relay-only peer already
    holds, a pending one included, and counts no inbound peer and no
    Tor, I2P or CJDNS one. Whether the dial is reached is the assertion.
    """
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn)
    manager = a_manager(peer_db=peer_db)
    if held.status == P2pConnStatus.Open:
        manager.pending_connections[held.id] = held
    else:
        manager.connections[held.id] = held
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled == ([drawn] if dials else [])


def a_seeding_manager(
    a_manager: AManagerFactory,
    *,
    held: Sequence[BIP155Network] = (),
    elapsed: float = 0.0,
    use_dns_seed: bool = True,
    addnode_args: Sequence[str] = (),
    seednode: Sequence[str] = (),
    conns: Sequence[Any] = (),
) -> tuple[P2pManager, list[list[NetworkAddressV2]]]:
    """Build a mainnet manager whose peer db holds only the `held` networks.

    What `add_addresses` is handed is returned beside the manager, and
    the dial start is backdated by `elapsed` seconds.
    """
    added: list[list[NetworkAddressV2]] = []
    peer_db = a_peer_db_stub(
        is_empty=True,
        holds_network=lambda network_id: network_id in held,
        add_addresses=lambda addresses, **_kwargs: added.append(list(addresses)),
    )
    manager = a_manager(
        conns, peer_db=peer_db, addnode_args=addnode_args, seednode=seednode
    )
    manager.node.chain = Main()
    manager.use_dns_seed = use_dns_seed
    manager._dial_start = time.time() - elapsed
    return manager, added


def test_no_fixed_seed_is_added_within_the_first_minute(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1099: DNS seeding and `-addnode` are given Core's sixty seconds."""
    manager, added = a_seeding_manager(a_manager, elapsed=59)
    asyncio.run(manager._maybe_dial_more_peers())
    assert added == []
    assert manager.add_fixed_seeds


@pytest.mark.parametrize(
    ("held", "networks"),
    [
        pytest.param((), {BIP155Network.IPV4, BIP155Network.IPV6}, id="none-held"),
        pytest.param((BIP155Network.IPV4,), {BIP155Network.IPV6}, id="ipv4-held"),
    ],
)
def test_the_fixed_seeds_of_every_empty_network_are_added_after_a_minute(
    a_manager: AManagerFactory,
    held: Sequence[BIP155Network],
    networks: set[BIP155Network],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1099: past sixty seconds, the seeds of each empty reachable network.

    Core adds the seeds of the reachable networks `addrman` holds nothing
    for, and only once: a second pass adds nothing more.

    `_fixed_seed_timestamp` pinned (issue #1571): it draws a fresh
    random age each call, and the comparison below calls
    `fixed_seed_addresses` a second time on its own -- unpinned, the two
    calls would differ only on that draw and fail this equality for a
    reason that has nothing to do with what this test is about.
    """
    monkeypatch.setattr(address_module, "_fixed_seed_timestamp", lambda: 0)
    manager, added = a_seeding_manager(a_manager, held=held, elapsed=61)
    asyncio.run(manager._maybe_dial_more_peers())
    (seeds,) = added
    assert {address.network_id for address in seeds} == networks
    assert seeds == [
        address
        for address in fixed_seed_addresses(Main().fixed_seeds)
        if address.network_id in networks
    ]
    assert not manager.add_fixed_seeds
    manager._next_fixed_seeds_check = 0.0
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(added) == 1


def test_the_fixed_seeds_have_one_internal_source(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ThreadOpenConnections` passes `SetInternal("fixedseeds")` to `Add`."""
    peer_db = PeerDB(cast("Any", None), None)
    sources: list[NetworkAddressV2 | None] = []
    monkeypatch.setattr(
        peer_db,
        "add_addresses",
        lambda _addresses, *, source, **_: sources.append(source),
    )
    manager = a_manager(peer_db=peer_db)
    manager.node.chain = Main()
    manager._dial_start = time.time() - 61
    manager._maybe_add_fixed_seeds()
    assert sources == [internal_source("fixedseeds")]


def test_a_fixed_seed_s_own_backdating_is_not_penalized_again(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1571: `_maybe_add_fixed_seeds` passes `AddrMan::Add`'s own 0s default.

    `add_addresses`'s own default `time_penalty` is the flat 2h gossip
    discount (`_GOSSIP_TIME_PENALTY`) -- right for `net_processing.cpp`'s
    `ADDR`/`ADDRV2` handler, which is the only caller `AddrMan::Add`'s
    default does not already suit. `ThreadOpenConnections`'s own
    `addrman.get().Add(seed_addrs, local)` passes no third argument
    (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag), so a
    fixed seed's own one-to-two-week backdating must reach `peer_db`
    whole. A real `PeerDB`, not the stub used elsewhere in this file: the
    stub only records what it was handed and never runs the penalty
    math, so it cannot tell a passed-through timestamp from a penalized
    one.
    """
    stamp = int(time.time()) - 10 * 24 * 3600  # ten days old, past the 2h penalty
    monkeypatch.setattr(address_module, "_fixed_seed_timestamp", lambda: stamp)
    peer_db = PeerDB(cast("Any", None), None)
    manager = a_manager(peer_db=peer_db)
    manager.node.chain = Main()
    manager._dial_start = time.time() - 61
    # `_maybe_add_fixed_seeds` directly, not the full async
    # `_maybe_dial_more_peers`: the latter draws and dials past it once
    # the store holds something, which would leave a real `Connection`
    # task behind for this synchronous call to never await.
    manager._maybe_add_fixed_seeds()
    assert peer_db.addresses
    assert {address.timestamp for address in peer_db.addresses} == {stamp}


def test_no_fixed_seed_is_added_where_every_reachable_network_is_held(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1099: a table holding IPv4 and IPv6 gets none, and keeps asking."""
    held = (BIP155Network.IPV4, BIP155Network.IPV6)
    manager, added = a_seeding_manager(a_manager, held=held, elapsed=61)
    asyncio.run(manager._maybe_dial_more_peers())
    assert added == []
    assert manager.add_fixed_seeds


def test_fixed_seeds_off_by_config_is_set_at_construction(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1192: `Config.fixed_seeds=False` (`-fixedseeds=0`) reaches this.

    Through construction, not poked onto the attribute afterward: the
    fixture's own `fixed_seeds=False` is what `P2pManager.__init__`
    reads `node.config.fixed_seeds` from.
    """
    manager = a_manager(fixed_seeds=False)
    assert manager.add_fixed_seeds is False


def test_fixed_seeds_off_by_config_adds_nothing(a_manager: AManagerFactory) -> None:
    """ISS 1192: `Config.fixed_seeds=False` (`-fixedseeds=0`) reaches this."""
    manager, added = a_seeding_manager(a_manager, use_dns_seed=False, elapsed=61)
    manager.add_fixed_seeds = False
    asyncio.run(manager._maybe_dial_more_peers())
    assert added == []


def test_a_seednode_makes_fixed_seeds_wait_the_same_as_an_addnode(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1192: Core's own `!dnsseed && !use_seednodes` guards the arm.

    A `-seednode` alone, DNS seeding off, is not "nothing else may fill
    the table": fixed seeds wait the full minute the same as with an
    `-addnode`.
    """
    manager, added = a_seeding_manager(
        a_manager, use_dns_seed=False, seednode=["1.2.3.4:8333"]
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert added == []


@pytest.mark.parametrize(
    ("addnode_args", "adds"),
    [
        pytest.param((), True, id="no-addnode"),
        pytest.param(["1.2.3.4:8333"], False, id="addnode"),
    ],
)
def test_the_fixed_seeds_are_added_at_once_without_dns_seeding(
    a_manager: AManagerFactory, addnode_args: Sequence[str], *, adds: bool
) -> None:
    """ISS 1099: with DNS seeding off and no `-addnode`, Core does not wait."""
    manager, added = a_seeding_manager(
        a_manager, use_dns_seed=False, addnode_args=addnode_args
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert bool(added) is adds


@pytest.mark.parametrize(
    ("full_relay", "block_relay", "adds"),
    [(8, 0, True), (8, 2, True), (8, 3, False), (11, 0, False)],
)
def test_fixed_seeds_wait_on_the_outbound_grant_not_the_targets(
    a_manager: AManagerFactory, full_relay: int, block_relay: int, *, adds: bool
) -> None:
    """ISS 1099, 1095: Core's `semOutbound` holds eleven, not the two targets.

    `ThreadOpenConnections` takes a grant before its fixed-seed step and
    counts peers of either kind after it, so eight full-relay and two
    block-relay-only peers, both targets met, still leave it to seed;
    eleven automatic peers fill the grant, and the step is not reached.
    """
    conns = automatic_conns(full_relay, block_relay)
    manager, added = a_seeding_manager(a_manager, elapsed=61, conns=conns)
    asyncio.run(manager._maybe_dial_more_peers())
    assert bool(added) is adds
    assert manager.add_fixed_seeds is not adds


def test_the_tables_are_walked_for_fixed_seeds_once_per_cores_pass(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1099: Core looks once per 500ms pass of its loop, not every 100ms.

    Every network held keeps the step asking, so the second pass, right
    after the first, is the one the cadence turns away.
    """
    asked: list[int] = []

    def holds_network(network_id: int) -> bool:
        asked.append(network_id)
        return True

    peer_db = a_peer_db_stub(is_empty=True, holds_network=holds_network)
    manager = a_manager(peer_db=peer_db)
    manager._dial_start = time.time() - 61
    asyncio.run(manager._maybe_dial_more_peers())
    asyncio.run(manager._maybe_dial_more_peers())
    assert asked == [BIP155Network.IPV4, BIP155Network.IPV6]
    manager._next_fixed_seeds_check = 0.0
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(asked) == 4


def test_a_fixed_seed_step_that_raises_is_logged(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1099: a store that raises while seeding does not end the loop."""
    peer_db = a_peer_db_stub(is_empty=True, holds_network=refuses_to_be_asked)
    manager = a_manager(peer_db=peer_db)
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    assert asyncio.run(one_pass(manager)) is True
    assert logged


def test_a_held_answered_peer_does_not_stop_the_dialling(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1201: the gossiped table is still drawn from, in the same pass.

    The answered table holds only the peer already connected, so every
    draw from it is refused; Core's coin and its hundred draws still
    reach the gossiped address. A real `PeerDB`, and the coin forced to
    the answered table on the first draw, so the pass has to draw again.
    """
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    coins = iter([1, 0])

    class Coins(random.Random):
        @override
        def randrange(self, start: int, *args: Any, **kwargs: Any) -> int:
            return (
                next(coins) if start == 2 else super().randrange(start, *args, **kwargs)
            )

    held = a_full_node("1.2.3.4", 8333)
    gossiped = a_full_node("5.6.7.8", 8333)
    peer_db = PeerDB(cast("Any", None), None)
    peer_db._rng = Coins()
    peer_db.add_addresses([held, gossiped])
    peer_db.add_active_address(held)
    manager = a_manager([a_conn(1, automatic=True, address=held)], peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert [a.address for a in dialled] == [gossiped.address]


def draws_of(*addresses: NetworkAddressV2) -> tuple[list[None], Any]:
    """Return a record of the draws made, and a draw answering `addresses`."""
    drawn: list[None] = []
    queue = iter(addresses)

    def draw() -> NetworkAddressV2:
        drawn.append(None)
        return next(queue)

    return drawn, draw


def test_a_draw_in_a_held_group_draws_again(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1201: Core's loop `continue`s on an outbound peer's group.

    `1.2.9.9` shares the `/16` of the outbound peer at `1.2.3.4`, so the
    pass draws again and dials `5.6.7.8`.
    """
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    same_group = a_full_node("1.2.9.9", 8333)
    other = a_full_node("5.6.7.8", 8333)
    drawn, draw = draws_of(same_group, other)
    peer_db = a_peer_db_stub(is_empty=False, random_address=draw)
    held = a_conn(1, address=peer_address("1.2.3.4", 8333))
    manager = a_manager([held], peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == 2
    assert dialled == [other]


@pytest.mark.parametrize(
    ("held_host", "dials"), [("1.2.3.4", False), ("5.6.7.8", True)]
)
def test_a_host_held_on_any_port_is_not_dialled_again(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    held_host: str,
    *,
    dials: bool,
) -> None:
    """ISS 1304: Core's `AlreadyConnectedToAddress` compares no port.

    An inbound peer on its ephemeral port holds its host: a draw of the
    same host on its listening port is not dialled, and one of another
    host is. Inbound, so no network group is in the way.
    """
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    # the services `_passed_over` asks of a draw
    drawn_address = a_full_node("1.2.3.4", 8333)
    _, draw = draws_of(drawn_address)
    peer_db = a_peer_db_stub(is_empty=False, random_address=draw)
    held = a_conn(1, address=peer_address(held_host, 55555), inbound=True)
    manager = a_manager([held], peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled == ([drawn_address] if dials else [])


@pytest.mark.parametrize("refusal", ["connected", "discouraged"])
def test_a_draw_refused_otherwise_ends_the_pass(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """ISS 1201: Core's loop breaks with it, and nothing is dialled.

    `OpenNetworkConnection` returns without dialling an address already
    connected or discouraged, so the pass ends there. The peer already
    connected is inbound, adding no group, so the group check does not
    reach it first.
    """
    # a double that is never awaited, so it records without a body
    dial = AsyncMock(return_value=None)
    monkeypatch.setattr(manager_module, "dial", dial)
    refused = a_full_node("1.2.3.4", 8333)
    drawn, draw = draws_of(refused, a_full_node("5.6.7.8", 8333))
    peer_db = a_peer_db_stub(is_empty=False, random_address=draw)
    if refusal == "connected":
        manager = a_manager([a_conn(1, address=refused, inbound=True)], peer_db=peer_db)
    else:
        manager = a_manager(peer_db=peer_db)
        manager.discourage(refused)
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == 1
    assert dial.await_count == 0


@pytest.mark.parametrize("port", [8333, 18444])
def test_a_local_address_drawn_ends_the_pass(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    """ISS 1238: "if we selected an invalid or local address, restart".

    `IsLocal` compares the host alone, `mapLocalHost` being keyed by
    `CNetAddr`: this node's own address on another port ends the pass
    too. The draw has no services, so it would be passed over, not end
    the pass, were `_passed_over` asked first.
    """
    dial = AsyncMock(return_value=None)
    monkeypatch.setattr(manager_module, "dial", dial)
    drawn, draw = draws_of(peer_address("1.2.3.4", port), a_full_node("5.6.7.8", 8333))
    manager = a_manager(peer_db=a_peer_db_stub(is_empty=False, random_address=draw))
    manager.local_addresses = frozenset({host_key(peer_address("1.2.3.4", 8333))})
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == 1
    assert dial.await_count == 0


def test_discover_keeps_each_routable_interface_address_by_host(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1238: Core's `Discover`, each address through `AddLocal`.

    A private address is not routable, and `AddLocal` refuses it.
    """
    interfaces = [ip_address("1.2.3.4"), ip_address("192.168.1.2")]
    monkeypatch.setattr(manager_module, "local_addresses", lambda: interfaces)
    manager = a_manager()
    manager._discover()
    assert manager.local_addresses == {host_key(peer_address("1.2.3.4", 0))}


@pytest.mark.parametrize("listen", [True, False])
def test_run_discovers_where_it_listens_and_nowhere_else(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, *, listen: bool
) -> None:
    """ISS 1238: `Discover` at start-up, `-listen=0` soft-sets it off.

    No `discover=` is given, so `a_manager`'s own sentinel ties it to
    `listen`, `Config.discover`'s default (ISS 1330).
    """
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    port = get_random_port()
    manager = a_manager(port=port, listen=listen)
    try:
        assert manager.start_listener()
        wait_until(manager.loop.is_running)
        expected = {host_key(peer_address("1.2.3.4", port))} if listen else set()
        assert manager.local_addresses == expected
    finally:
        manager.stop()
        manager.join(timeout=10)


def test_run_discovers_under_listen_0_discover_1(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1330: an explicit `-discover=1` records addresses under `-listen=0`.

    Core calls `Discover()` off `should_discover`, never off `fListen`
    (`P2pManager._discover`'s own docstring), which is exactly what
    `-listen=0 -discover=1` could not do before this: `_bind` never
    runs, so `manager.listening` stays clear, but `local_addresses` is
    filled all the same.
    """
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    port = get_random_port()
    manager = a_manager(port=port, listen=False, discover=True)
    try:
        assert manager.start_listener()
        wait_until(manager.loop.is_running)
        assert not manager.listening.is_set()
        assert manager.local_addresses == {host_key(peer_address("1.2.3.4", port))}
    finally:
        manager.stop()
        manager.join(timeout=10)


def an_onion_host() -> str:
    """Return the name of a valid onion v3 address, which nothing can bind."""
    return str(SpecialAddress(BIP155Network.TORV3, bytes(32)))


def test_bind_binds_the_addresses_given_and_no_other(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1257: `-bind` replaces every interface, at `-port` without one."""
    port, other = get_random_port(), get_random_port()
    manager = a_manager(port=port, bind=["127.0.0.1", f"127.0.0.1:{other}"])
    sockets = manager._bind()
    try:
        assert [s.getsockname()[:2] for s in sockets] == [
            ("127.0.0.1", port),
            ("127.0.0.1", other),
        ]
        assert manager.listening.is_set()
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_bind_binds_an_onion_tagged_address_after_the_plain_ones(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1257: `InitBinds` binds `vBinds` and then `onion_binds`."""
    tagged, plain = get_random_port(), get_random_port()
    manager = a_manager(bind=[f"127.0.0.1:{tagged}=onion", f"127.0.0.1:{plain}"])
    sockets = manager._bind()
    try:
        assert [s.getsockname()[1] for s in sockets] == [plain, tagged]
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_bind_binds_the_loopback_onion_listener_where_no_bind_is_given(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1666: `AppInitMain` adds `127.0.0.1:<port + 1>=onion`, first."""
    port = get_random_port()
    manager = a_manager(port=port)
    sockets = manager._bind()
    try:
        assert [s.getsockname()[:2] for s in sockets[:2]] == [
            ("127.0.0.1", port + 1),
            ("0.0.0.0", port),  # noqa: S104
        ]
        assert manager._onion_binds == {(IPv4Address("127.0.0.1"), port + 1)}
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_bind_adds_no_onion_listener_beside_a_bind(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1666: `-bind` of either kind is what `AppInitMain` looks for."""
    port, other = get_random_port(), get_random_port()
    manager = a_manager(port=port, bind=[f"127.0.0.1:{other}"])
    sockets = manager._bind()
    try:
        assert [s.getsockname()[1] for s in sockets] == [other]
        assert manager._onion_binds == set()
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_a_failed_default_onion_bind_ends_the_bind(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1666: the default onion bind is `BF_REPORT_ERROR` too.

    Nothing is bound past it, and `listening` is never set.
    """
    port = get_random_port()
    manager = a_manager(port=port)
    tried: list[tuple[str, int | None]] = []

    def refuse(family: int, host: str, port: int | None = None) -> socket.socket:
        tried.append((host, port))
        msg = "refused"
        raise OSError(msg)

    monkeypatch.setattr(manager, "_bind_one", refuse)
    with pytest.raises(OSError, match="refused"):
        manager._bind()
    assert tried == [("127.0.0.1", port + 1)]
    assert not manager.listening.is_set()


def test_a_taken_port_closes_the_default_onion_listener(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1666: the IPv4 bind fails after the onion one, which is closed.

    The sockets are read back rather than probed: an open one that nothing
    refers to is closed by its own finalizer, which hides the leak.
    """
    port = get_random_port()
    # The default `=onion` listener on a port the kernel picks: one on
    # `port + 1` fails first wherever another process holds it
    # (btclib-org/btclib-node#1785).
    monkeypatch.setattr(
        manager_module,
        "default_onion_bind",
        lambda _port: BindAddress(IPv4Address("127.0.0.1"), 0, onion=True),
    )
    manager = a_manager(port=port)
    bound: list[socket.socket] = []
    bind_one = manager._bind_one

    def recording(*args: Any) -> socket.socket:
        bound.append(bind_one(*args))
        return bound[-1]

    monkeypatch.setattr(manager, "_bind_one", recording)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("", port))
        taken.listen()
        with pytest.raises(OSError, match=r"Unable to bind to 0\.0\.0\.0"):
            manager._bind()
    assert [server_socket.fileno() for server_socket in bound] == [-1]
    assert not manager.listening.is_set()


def test_a_bind_that_fails_closes_the_listeners_bound_before_it(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1257: each explicit bind is `BF_REPORT_ERROR`, and ends `_bind`.

    The second address has no sockaddr, as `BindListenPort` words it.
    """
    port = get_random_port()
    onion = f"{an_onion_host()}:{port}"
    manager = a_manager(bind=[f"127.0.0.1:{port}", onion])
    # a real onion address is written whole, as Core writes it (ISS 2573)
    refusal = f"Bind address family for {onion} not supported"
    # `excinfo` keeps the failed call's frames, and any socket they still
    # hold, alive past the block: the port is free only where it was closed
    with pytest.raises(OSError, match=f"^{re.escape(refusal)}$"):
        manager._bind()
    assert not manager.listening.is_set()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", port))


@pytest.mark.parametrize(
    ("option", "value", "secret"),
    [
        ("bind", f"{LEAK_I2P_WIF}.b32.i2p:8333", LEAK_I2P_WIF),
        ("whitebind", f"{LEAK_I2P_WIF}.b32.i2p:8333", LEAK_I2P_WIF),
    ],
)
def test_a_key_given_as_a_bind_is_not_in_the_family_refusal(
    a_manager: AManagerFactory, option: str, value: str, secret: str
) -> None:
    """ISS 2573: Core writes the resolved address; this names the value's place.

    An I2P host's label is written back in lowercase base32, so a key given
    there would be the key again.
    """
    manager = (
        a_manager(bind=[value]) if option == "bind" else a_manager(whitebind=[value])
    )
    with pytest.raises(OSError, match="Bind address family") as raised:
        manager._bind()
    assert str(raised.value) == (
        f"Bind address family for '...' (value 1 of -{option}) not supported"
    )
    assert not manager.listening.is_set()
    assert_secret_free(raised.value, [secret])


def test_a_permissioned_whitebind_family_refusal_writes_the_address_whole(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2650: a permissioned `-whitebind` holds no key in the names.

    `masked_address` would mask `noban@<onion>:<port>` because it does not
    read the `@`. `masked_permissioned_address` keeps the value whole, so
    the family refusal writes the address as Core writes it.
    """
    onion = f"{an_onion_host()}:8333"
    value = f"noban@{onion}"
    assert masked_address(value) == "'...'"
    assert masked_permissioned_address(value) is None
    manager = a_manager(whitebind=[value])
    with pytest.raises(OSError, match="Bind address family") as raised:
        manager._bind()
    assert str(raised.value) == f"Bind address family for {onion} not supported"
    assert not manager.listening.is_set()


def test_a_manager_whose_bind_names_nothing_ends_like_a_failed_bind(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1257: a `Config` built by hand can carry a `-bind` `cli` refused."""
    manager = a_manager(bind=["localhost"])
    assert not manager.start_listener()
    wait_until(lambda: not manager.is_alive())
    assert (
        manager.bind_error == "Cannot resolve -bind address: '...' (value 1 of -bind)"
    )


def test_run_with_bind_listens_where_asked_and_discovers_nothing(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1257: `Discover()` does not run under a `-bind` of one address."""
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    port = get_random_port()
    manager = a_manager(port=port, bind=[f"127.0.0.1:{port}"])
    try:
        assert manager.start_listener()
        wait_until(manager.loop.is_running)
        assert manager.local_addresses == frozenset()
        with closing(socket.create_connection(("127.0.0.1", port), timeout=10)):
            pass
    finally:
        manager.stop()
        manager.join(timeout=10)


@pytest.mark.parametrize(
    ("bind", "whitebind"),
    [
        (["0.0.0.0"], []),  # noqa: S104
        (["[::]"], []),
        ([], ["0.0.0.0:7"]),
        ([], ["[::]:7"]),
        (["127.0.0.1", "0.0.0.0"], []),  # noqa: S104
    ],
)
def test_run_discovers_where_a_bind_or_whitebind_takes_every_interface(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    bind: list[str],
    whitebind: list[str],
) -> None:
    """ISS 2249: Core's `should_discover` reads `IsBindAny` of each address.

    `_bind` is a stand-in that binds nothing: what is asserted is the
    discovery that runs ahead of it.
    """
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    manager = a_manager(bind=bind, whitebind=whitebind)
    monkeypatch.setattr(manager, "_bind", list)
    try:
        manager.start_listener()
        wait_until(manager.loop.is_running)
        assert manager.local_addresses == {host_key(peer_address("1.2.3.4", 0))}
    finally:
        manager.stop()
        manager.join(timeout=10)


@pytest.mark.parametrize(
    ("bind", "whitebind"),
    [
        (["0.0.0.0=onion"], []),
        (["127.0.0.1"], []),
        ([], ["127.0.0.1:7"]),
    ],
)
def test_run_discovers_nothing_where_no_bind_takes_every_interface(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    bind: list[str],
    whitebind: list[str],
) -> None:
    """ISS 2249: an `=onion` bind is not among `vBinds`, which Core reads."""
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    manager = a_manager(bind=bind, whitebind=whitebind)
    monkeypatch.setattr(manager, "_bind", list)
    try:
        manager.start_listener()
        wait_until(manager.loop.is_running)
        assert manager.local_addresses == frozenset()
    finally:
        manager.stop()
        manager.join(timeout=10)


@pytest.mark.parametrize("discover", [True, False])
def test_a_bound_routable_address_is_a_local_one_under_discover(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, *, discover: bool
) -> None:
    """ISS 1257: `Bind` calls `AddLocal` at `LOCAL_BIND`, but not for `=onion`.

    Nothing here owns a routable address, so the listener is a stand-in.
    """
    manager = a_manager(
        bind=["8.8.8.8:5", "8.8.4.4:6=onion", "192.168.1.2:7"], discover=discover
    )
    monkeypatch.setattr(manager, "_bind_one", lambda *_: socket.socket())
    for server_socket in manager._bind():
        server_socket.close()
    expected = {host_key(peer_address("8.8.8.8", 0))} if discover else set()
    assert manager.local_addresses == expected
    assert {i.score for i in manager.local_snapshot().values()} == (
        {LOCAL_BIND} if discover else set()
    )


def test_externalip_is_a_local_address_whether_or_not_it_discovers(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1445: `AddLocal(addr, LOCAL_MANUAL)`, which `-discover=0` keeps.

    A private address is not routable: `AddLocal` refuses it, silently.
    """
    manager = a_manager(externalip=["8.8.8.8:7", "192.168.1.2:7"], discover=False)
    manager._add_externalip()
    assert manager.local_addresses == {host_key(peer_address("8.8.8.8", 0))}


@pytest.mark.parametrize("network", [BIP155Network.TORV3, BIP155Network.I2P])
def test_an_externalip_on_a_network_this_node_does_not_reach_is_kept(
    a_manager: AManagerFactory, network: BIP155Network
) -> None:
    """ISS 2249: Core adds `-externalip` with `add_even_if_unreachable`."""
    host = SpecialAddress(network, bytes(range(32)))
    manager = a_manager(externalip=[f"{host}:7"], discover=False)
    manager._add_externalip()
    assert manager.local_snapshot() == {
        host.packed: LocalService(host, 7, LOCAL_MANUAL)
    }


def test_add_local_keeps_an_unreachable_network_only_where_told_to(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2249: `AddLocal` refuses it unless `add_even_if_unreachable`."""
    host = SpecialAddress(BIP155Network.TORV3, bytes(32))
    manager = a_manager()
    assert not manager._add_local(host, 7, LOCAL_MANUAL)
    assert manager.local_addresses == frozenset()
    assert manager._add_local(host, 7, LOCAL_MANUAL, add_even_if_unreachable=True)
    assert manager.local_addresses == {host.packed}


def test_add_local_and_discover_log_no_address(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 2249: Core logs these addresses only under `-logips`, off."""
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    logged, info = log_recorder()
    manager = a_manager(externalip=["8.8.8.8:7"], discover=True)
    monkeypatch.setattr(manager.logger, "info", info)
    manager._add_externalip()
    manager._discover()
    assert manager.local_addresses == {
        host_key(peer_address("8.8.8.8", 0)),
        host_key(peer_address("1.2.3.4", 0)),
    }
    assert logged == []


def test_discover_keeps_what_it_finds_only_under_discover(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1445: `AddLocal` at `LOCAL_IF` is refused under `-discover=0`."""
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    manager = a_manager(discover=False)
    manager._discover()
    assert manager.local_addresses == frozenset()


@pytest.mark.parametrize(
    "value",
    [
        "nowhere.invalid",
        "0.0.0.0",  # noqa: S104
        "",
    ],
)
@pytest.mark.parametrize("listen", [True, False])
def test_a_manager_whose_externalip_names_nothing_ends_like_a_failed_bind(
    a_manager: AManagerFactory, value: str, *, listen: bool
) -> None:
    """ISS 1445: a `Config` built by hand can carry one `cli` would refuse."""
    manager = a_manager(externalip=[value], listen=listen)
    assert not manager.start_listener()
    wait_until(lambda: not manager.is_alive())
    assert manager.bind_error == (
        "Cannot resolve -externalip address: '...' (value 1 of -externalip)"
    )


def test_a_key_given_as_an_externalip_is_not_in_the_refusal(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2521: Core's `ResolveErrMsg` quotes it; this names its place."""
    manager = a_manager(externalip=["1.2.3.4", LEAK_WIF], listen=False)
    with pytest.raises(ValueError, match="-externalip") as raised:
        manager._add_externalip()
    assert str(raised.value) == (
        "Cannot resolve -externalip address: '...' (value 2 of -externalip)"
    )
    assert_secret_free(raised.value, [LEAK_WIF])


def test_run_records_externalip_and_discovers_nothing_else(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1445: `-externalip` turns `-discover` off, and is a local address."""
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    manager = a_manager(externalip=["8.8.8.8"])
    try:
        assert manager.start_listener()
        wait_until(manager.loop.is_running)
        assert manager.local_addresses == {host_key(peer_address("8.8.8.8", 0))}
    finally:
        manager.stop()
        manager.join(timeout=10)


def test_a_known_local_address_takes_a_new_port_and_a_higher_score(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1445: `AddLocal` scores a known address one above the new score."""
    manager = a_manager()
    host = ip_address("8.8.8.8")
    key = host_key(peer_address("8.8.8.8", 0))
    assert manager._add_local(host, 1, LOCAL_BIND)
    assert manager._add_local(host, 2, LOCAL_MANUAL)
    assert manager.local_info[key] == LocalService(host, 2, LOCAL_MANUAL + 1)
    assert manager._add_local(host, 3, LOCAL_BIND)
    assert manager.local_info[key] == LocalService(host, 2, LOCAL_MANUAL + 1)


def test_seen_local_raises_the_score_of_a_known_host_whatever_its_port(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1646: `SeenLocal` adds one by host, and says whether it knew it."""
    manager = a_manager()
    host = ip_address("8.8.8.8")
    manager._add_local(host, 7, LOCAL_BIND)
    assert manager.seen_local(host)
    assert manager.seen_local(host)
    assert manager.local_info[host_key(peer_address("8.8.8.8", 0))] == LocalService(
        host, 7, LOCAL_BIND + 2
    )
    assert not manager.seen_local(ip_address("8.8.4.4"))


def test_the_snapshot_is_a_copy_no_later_score_reaches(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1647: what `getnetworkinfo` reads is not changed by `seen_local`."""
    manager = a_manager()
    host = ip_address("8.8.8.8")
    manager._add_local(host, 7, LOCAL_BIND)
    snapshot = manager.local_snapshot()
    manager.seen_local(host)
    assert [info.score for info in snapshot.values()] == [LOCAL_BIND]
    assert [info.score for info in manager.local_snapshot().values()] == [
        LOCAL_BIND + 1
    ]


@pytest.mark.parametrize("reach", ["add", "seen", "snapshot"])
def test_every_reach_of_the_local_table_waits_for_its_lock(
    a_manager: AManagerFactory, reach: str
) -> None:
    """ISS 1646: `Node`'s thread and this manager's share `local_info`."""
    manager = a_manager()
    host = ip_address("8.8.8.8")
    manager._add_local(host, 7, LOCAL_BIND)
    calls = {
        "add": lambda: manager._add_local(host, 7, LOCAL_MANUAL),
        "seen": lambda: manager.seen_local(host),
        "snapshot": manager.local_snapshot,
    }
    worker = threading.Thread(target=calls[reach])
    with manager._local_lock:
        worker.start()
        worker.join(timeout=0.3)
        assert worker.is_alive()
    worker.join(timeout=10)
    assert not worker.is_alive()


def test_externalip_without_a_port_takes_the_first_bind_ports(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1445: `GetListenPort` is the first `-bind` naming a port."""
    manager = a_manager(
        port=1,
        bind=["127.0.0.1=onion", "127.0.0.1", "127.0.0.2:77"],
        externalip=["8.8.8.8"],
    )
    manager._add_externalip()
    assert manager.local_info[host_key(peer_address("8.8.8.8", 0))].port == 77
    plain = a_manager(port=1, externalip=["8.8.8.8"])
    plain._add_externalip()
    assert plain.local_info[host_key(peer_address("8.8.8.8", 0))].port == 1


def an_announcing_manager(
    a_manager: AManagerFactory, **options: Any
) -> tuple[P2pManager, Any]:
    """Return a manager that knows 8.8.8.8:7 as its own, and a peer to tell."""
    manager = a_manager(externalip=["8.8.8.8:7"], **options)
    manager._add_externalip()
    conn = a_conn(1)
    conn.addr_relay_enabled = True
    return manager, conn


def test_a_relaying_peer_is_told_the_local_address_once_in_a_while(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1641: `MaybeSendAddr` tells a new peer at once, then draws a wait."""
    manager, conn = an_announcing_manager(a_manager)
    monkeypatch.setattr(secrets.SystemRandom, "expovariate", lambda self, rate: 100.0)
    manager._maybe_send_local_addr(conn, 1000.0)
    [announced] = conn.sent
    assert announced.addresses == (
        peer_address("8.8.8.8", 7, 1000, int(local_services(manager.node.config))),
    )
    assert conn.next_local_addr_send == 1100.0
    manager._maybe_send_local_addr(conn, 1099.0)
    assert len(conn.sent) == 1
    manager._maybe_send_local_addr(conn, 1100.0)
    assert len(conn.sent) == 1
    manager._send_queued_addrs(conn, 1100.0)
    assert len(conn.sent) == 2


def test_a_later_self_announcement_resets_what_the_peer_knows(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1851: Core resets `m_addr_known` before every later announcement.

    The first is sent without being recorded; a later one empties the
    filter and is recorded once it is sent.
    """
    manager, conn = an_announcing_manager(a_manager)
    monkeypatch.setattr(secrets.SystemRandom, "expovariate", lambda self, rate: 100.0)
    gossiped = service_key(peer_address("1.2.3.4", 18444))
    conn.addr_known.add(gossiped)
    manager._maybe_send_local_addr(conn, 1000.0)
    local = service_key(peer_address("8.8.8.8", 7))
    assert gossiped in conn.addr_known
    assert local not in conn.addr_known
    manager._maybe_send_local_addr(conn, 1100.0)
    assert len(conn.sent) == 1
    assert gossiped not in conn.addr_known
    manager._send_queued_addrs(conn, 1100.0)
    assert len(conn.sent) == 2
    assert local in conn.addr_known


def test_a_later_self_announcement_goes_with_the_relayed_addresses(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1867: Core queues a later announcement beside the other addresses."""
    manager, conn = an_announcing_manager(a_manager)
    monkeypatch.setattr(secrets.SystemRandom, "expovariate", lambda self, rate: 100.0)
    manager._maybe_send_local_addr(conn, 1000.0)
    relayed = peer_address("1.2.3.4", 18444, 1000)
    conn.push_address(relayed)
    manager._maybe_send_local_addr(conn, 1100.0)
    manager._send_queued_addrs(conn, 1100.0)
    assert [a.address for a in conn.sent[-1].addresses] == [
        relayed.address,
        peer_address("8.8.8.8", 7).address,
    ]


def test_queued_addresses_are_sent_once_in_thirty_seconds_on_average(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1867: `MaybeSendAddr` sends the queue, then draws a wait."""
    manager = a_manager()
    conn = a_conn(1)
    conn.addr_relay_enabled = True
    monkeypatch.setattr(secrets.SystemRandom, "expovariate", lambda self, rate: 30.0)
    first = peer_address("1.2.3.4", 18444, 1000)
    second = peer_address("1.2.3.5", 18444, 1000)
    conn.push_address(first)
    manager._send_queued_addrs(conn, 1000.0)
    [sent] = conn.sent
    assert sent.addresses == (first,)
    assert conn.next_addr_send == 1030.0
    assert conn.take_addresses() == []
    conn.push_address(second)
    manager._send_queued_addrs(conn, 1030.0)
    assert len(conn.sent) == 1
    manager._send_queued_addrs(conn, 1031.0)
    assert conn.sent[-1].addresses == (second,)


def test_queued_addresses_the_peer_knows_are_not_sent(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: an address that became known after it was queued is dropped."""
    manager = a_manager()
    conn = a_conn(1)
    conn.addr_relay_enabled = True
    known = peer_address("1.2.3.4", 18444, 1000)
    new = peer_address("1.2.3.5", 18444, 1000)
    conn.push_address(known)
    conn.push_address(new)
    conn.addr_known.add(service_key(known))
    manager._send_queued_addrs(conn, 1000.0)
    [sent] = conn.sent
    assert sent.addresses == (new,)
    assert service_key(new) in conn.addr_known


def test_an_empty_queue_sends_nothing_and_the_wait_is_still_drawn(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: no message is sent for an empty queue."""
    manager = a_manager()
    conn = a_conn(1)
    conn.addr_relay_enabled = True
    manager._send_queued_addrs(conn, 1000.0)
    assert conn.sent == []
    assert conn.next_addr_send > 1000.0


def test_a_peer_not_relaying_addresses_is_sent_none(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: `MaybeSendAddr` returns first for a peer without relay."""
    manager = a_manager()
    conn = a_conn(1)
    conn.push_address(peer_address("1.2.3.4", 18444, 1000))
    manager._send_queued_addrs(conn, 1000.0)
    assert conn.sent == []
    assert conn.next_addr_send == 0.0


def test_a_peer_wanting_addr_version_1_is_sent_queued_addresses_in_an_addr(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: `ADDR` for a peer not asking `ADDRV2`."""
    manager = a_manager()
    conn = a_conn(1)
    conn.addr_relay_enabled = True
    conn.prefer_addressv2 = False
    conn.push_address(peer_address("1.2.3.4", 18444, 1000))
    manager._send_queued_addrs(conn, 1000.0)
    [sent] = conn.sent
    assert isinstance(sent, Addr)


def an_address_on(network_id: BIP155Network) -> NetworkAddressV2:
    """Build an address on `network_id`, which IPv4 and IPv6 are not."""
    size = 32 if network_id in (BIP155Network.TORV3, BIP155Network.I2P) else 16
    return NetworkAddressV2(1000, 0, network_id, b"\x11" * size, 8333)


def test_an_address_addr_version_1_cannot_carry_is_not_queued_for_that_peer() -> None:
    """ISS 1867: `PushAddress` asks `IsAddrCompatible`."""
    onion = an_address_on(BIP155Network.TORV3)
    conn = a_conn(1)
    conn.prefer_addressv2 = False
    conn.push_address(onion)
    assert conn.take_addresses() == []
    conn.prefer_addressv2 = True
    conn.push_address(onion)
    assert conn.take_addresses() == [onion]


def test_a_full_queue_gives_a_random_place_to_the_next_address() -> None:
    """ISS 1867: `PushAddress` replaces one of `MAX_ADDR_TO_SEND` at random."""
    conn = a_conn(1)
    for index in range(MAX_ADDR_TO_SEND):
        conn.push_address(peer_address(f"1.2.{index // 250}.{index % 250 + 1}", 8333))
    last = peer_address("9.9.9.9", 8333)
    conn.push_address(last)
    queued = conn.take_addresses()
    assert len(queued) == MAX_ADDR_TO_SEND
    assert last in queued
    assert conn.take_addresses() == []


def test_an_address_the_peer_knows_is_not_queued() -> None:
    """ISS 1867: `PushAddress` leaves out what `m_addr_known` holds."""
    conn = a_conn(1)
    known = peer_address("1.2.3.4", 18444, 1000)
    conn.addr_known.add(service_key(known))
    conn.push_address(known)
    assert conn.take_addresses() == []


def peers_to_relay_to(count: int) -> list[Any]:
    """Return `count` peers taking part in address relay."""
    conns = [a_conn(conn_id) for conn_id in range(1, count + 1)]
    for conn in conns:
        conn.addr_relay_enabled = True
    return conns


def test_a_reachable_address_is_relayed_to_two_other_peers(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: `RelayAddress` pushes a reachable address to two peers."""
    conns = peers_to_relay_to(6)
    manager = a_manager(conns)
    address = peer_address("5.6.7.8", 8333, 1000)
    manager.relay_address(conns[0], address, 1000.0)
    queued = {conn.id: conn.take_addresses() for conn in conns}
    assert queued[1] == []
    assert sorted(len(v) for v in queued.values()) == [0, 0, 0, 0, 1, 1]
    assert all(v in ([], [address]) for v in queued.values())


def test_an_address_is_not_relayed_back_to_the_peer_that_gossiped_it(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: `RelayAddress` leaves out the originator."""
    conns = peers_to_relay_to(2)
    manager = a_manager(conns)
    address = peer_address("5.6.7.8", 8333, 1000)
    manager.relay_address(conns[0], address, 1000.0)
    assert conns[0].take_addresses() == []
    assert conns[1].take_addresses() == [address]


def test_an_address_is_relayed_only_to_peers_that_can_carry_it(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: `RelayAddress` asks `IsAddrCompatible` of each peer."""
    conns = peers_to_relay_to(7)
    v1_peers = conns[1:4]
    for conn in v1_peers:
        conn.prefer_addressv2 = False
    manager = a_manager(conns)
    for port in range(1, 21):
        onion = replace(an_address_on(BIP155Network.TORV3), port=port)
        manager.relay_address(conns[0], onion, 1000.0)
        queued = {conn.id: conn.take_addresses() for conn in conns}
        assert not [conn.id for conn in v1_peers if queued[conn.id]]
        assert sum(len(v) for v in queued.values()) in (1, 2)


def test_an_address_is_not_relayed_to_a_peer_outside_address_relay(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: `RelayAddress` chooses among `m_addr_relay_enabled` peers."""
    conns = peers_to_relay_to(3)
    conns[1].addr_relay_enabled = False
    manager = a_manager(conns)
    manager.relay_address(conns[0], peer_address("5.6.7.8", 8333, 1000), 1000.0)
    assert conns[1].take_addresses() == []
    assert conns[2].take_addresses() != []


def test_an_address_goes_to_the_same_peers_within_a_day(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: the peers an address is relayed to rotate every 24 hours."""
    conns = peers_to_relay_to(20)
    manager = a_manager(conns)
    address = peer_address("5.6.7.8", 8333, 1000)
    originator = a_conn(99)

    def chosen(now: float) -> frozenset[int]:
        manager.relay_address(originator, address, now)
        return frozenset(conn.id for conn in conns if conn.take_addresses())

    assert chosen(100_000.0) == chosen(100_001.0)
    assert len({chosen(100_000.0 + day * 86_400) for day in range(8)}) > 1


@pytest.mark.parametrize(
    ("network_id", "relayed"),
    [
        (BIP155Network.TORV3, True),
        (BIP155Network.CJDNS, True),
        (BIP155Network.YGGDRASIL, False),
    ],
)
def test_an_unreachable_address_is_relayed_only_if_relayable(
    a_manager: AManagerFactory, network_id: BIP155Network, *, relayed: bool
) -> None:
    """ISS 1867: `RelayAddress` skips what is not reachable or relayable."""
    conns = peers_to_relay_to(4)
    manager = a_manager(conns)
    manager.relay_address(conns[0], an_address_on(network_id), 1000.0)
    assert any(conn.take_addresses() for conn in conns) is relayed


def test_manage_connections_pass_sends_the_queued_addresses(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1867: the queue is sent from the per-connection pass."""
    manager = a_manager()
    conn = a_conn(1)
    conn.addr_relay_enabled = True
    manager.connections[conn.id] = conn
    conn.push_address(peer_address("1.2.3.4", 18444, 1000))
    manager._prune_stale_connections(time.time())
    assert len(conn.sent) == 1


def test_a_peer_wanting_addr_version_1_is_told_in_an_addr_message(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1641: `MaybeSendAddr` sends `ADDR` to a peer not asking `ADDRV2`."""
    manager, conn = an_announcing_manager(a_manager)
    conn.prefer_addressv2 = False
    manager._maybe_send_local_addr(conn, 1000.0)
    [announced] = conn.sent
    assert isinstance(announced, Addr)
    [entry] = announced.addresses
    assert (str(entry.address.ip), entry.address.port) == ("::ffff:8.8.8.8", 7)
    assert entry.timestamp == 1000


@pytest.mark.parametrize(
    "reason", ["no relay", "not listening", "initial block download"]
)
def test_a_peer_is_not_told_where_core_does_not_tell_it(
    a_manager: AManagerFactory, reason: str
) -> None:
    """ISS 1641: `MaybeSendAddr` needs address relay, `fListen` and no IBD."""
    manager, conn = an_announcing_manager(a_manager)
    if reason == "no relay":
        conn.addr_relay_enabled = False
    elif reason == "not listening":
        manager.listen = False
    else:
        manager.node.is_initial_block_download = True
    manager._maybe_send_local_addr(conn, 1000.0)
    assert conn.sent == []
    assert conn.next_local_addr_send == 0.0


def test_a_peer_on_an_onion_listener_is_told_no_local_address(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1644: `GetLocal` keeps other networks' addresses from a Tor peer."""
    manager, conn = an_announcing_manager(a_manager)
    conn.inbound_onion = True
    manager._maybe_send_local_addr(conn, 1000.0)
    assert conn.sent == []
    assert conn.next_local_addr_send > 1000.0


@pytest.mark.parametrize("addrv2", [True, False])
def test_an_onion_externalip_is_told_only_to_a_peer_on_an_onion_listener(
    a_manager: AManagerFactory, *, addrv2: bool
) -> None:
    """ISS 2249: `GetLocal` keeps an onion address for a Tor peer.

    An `addr` message cannot carry it, and `MaybeSendAddr` checks
    `IsAddrCompatible` before the first announcement.
    """
    host = SpecialAddress(BIP155Network.TORV3, bytes(32))
    manager = a_manager(externalip=["8.8.8.8:7", f"{host}:7"])
    manager._add_externalip()
    tor = a_conn(1, inbound=True, inbound_onion=True)
    clear = a_conn(2, inbound=True)
    for conn in (tor, clear):
        conn.addr_relay_enabled = True
        conn.prefer_addressv2 = addrv2
        manager._maybe_send_local_addr(conn, 1000.0)
        assert conn.next_local_addr_send > 1000.0
    services = int(local_services(manager.node.config))
    onion = NetworkAddressV2(1000, services, BIP155Network.TORV3, host.packed, 7)
    assert [m.addresses for m in tor.sent] == ([(onion,)] if addrv2 else [])
    ip = peer_address("8.8.8.8", 7, 1000, services)
    assert [m.addresses for m in clear.sent] == [(ip,) if addrv2 else (addr_entry(ip),)]


def test_a_peer_is_told_nothing_where_the_node_has_no_address(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1641: `GetLocalAddrForPeer` finds none; the wait is still drawn."""
    manager = a_manager()
    conn = a_conn(1)
    conn.addr_relay_enabled = True
    manager._maybe_send_local_addr(conn, 1000.0)
    assert conn.sent == []
    assert conn.next_local_addr_send > 1000.0


def test_manage_connections_pass_tells_a_relaying_peer(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1641: the announcement is made from the per-connection pass."""
    manager, conn = an_announcing_manager(a_manager)
    manager.connections[conn.id] = conn
    manager._prune_stale_connections(time.time())
    assert len(conn.sent) == 1


def test_the_address_a_peer_sees_is_told_under_discover_when_nothing_is_held(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1641: `IsPeerAddrLocalGood` lets an inbound peer's view stand in."""
    manager = a_manager()
    conn = a_conn(1, address=peer_address("9.9.9.9", 5), inbound=True)
    conn.addr_relay_enabled = True
    conn.version_message = SimpleNamespace(
        addr_recv=SimpleNamespace(ip=ip_address("::ffff:5.6.7.8"), port=1234)
    )
    manager._maybe_send_local_addr(conn, 1000.0)
    [announced] = conn.sent
    [seen] = announced.addresses
    assert (seen.address, seen.port) == (ip_address("5.6.7.8").packed, 1234)


def test_an_outbound_peer_is_told_the_listening_port_not_its_own(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1641: an outbound peer cannot see the listening port."""
    manager = a_manager(port=9)
    conn = a_conn(1, address=peer_address("9.9.9.9", 5), inbound=False)
    conn.addr_relay_enabled = True
    conn.version_message = SimpleNamespace(
        addr_recv=SimpleNamespace(ip=ip_address("::ffff:5.6.7.8"), port=1234)
    )
    manager._maybe_send_local_addr(conn, 1000.0)
    [announced] = conn.sent
    [seen] = announced.addresses
    assert (seen.address, seen.port) == (ip_address("5.6.7.8").packed, 9)


def test_a_pass_draws_a_hundred_times_at_most(a_manager: AManagerFactory) -> None:
    """ISS 1201: `ThreadOpenConnections` gives up after its hundredth draw."""
    held = peer_address("1.2.3.4", 8333)
    drawn: list[None] = []

    def draw() -> NetworkAddressV2:
        drawn.append(None)
        return held

    peer_db = a_peer_db_stub(is_empty=False, random_address=draw)
    manager = a_manager([a_conn(1, address=held)], peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == 100


def test_an_empty_draw_ends_the_pass(a_manager: AManagerFactory) -> None:
    """ISS 1201: nothing dialable is an answer, not a hundred of them."""
    drawn: list[None] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn.append(None))
    manager = a_manager(peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == 1


def test_a_pass_dials_once_and_draws_no_more(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1201: one `OpenNetworkConnection` per iteration of Core's loop."""
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    peer_db = a_peer_db_stub(
        is_empty=False, random_address=lambda: a_full_node("5.6.7.8", 8333)
    )
    manager = a_manager(peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(dialled) == 1


def refuses_to_be_asked() -> NoReturn:
    """Stand in for `random_address`, unreachable."""
    raise RuntimeError("no")


async def asks_no_dns_server(seed: str) -> None:
    """Stand in for a `query_dns_seed` that never touches a real server."""
    return


def test_connect_turns_off_addrman_outgoing(a_manager: AManagerFactory) -> None:
    """`node.config.connect` non-empty: `use_addrman_outgoing` is `False`."""
    manager = a_manager(connect=["1.2.3.4:8333"])
    assert manager.use_addrman_outgoing is False


def test_no_connect_leaves_addrman_outgoing_on(a_manager: AManagerFactory) -> None:
    """`node.config.connect` empty, the ordinary case: the draw stays on."""
    manager = a_manager()
    assert manager.use_addrman_outgoing is True


def test_maybe_dial_more_peers_is_a_noop_under_connect(
    a_manager: AManagerFactory,
) -> None:
    """Under `-connect`, the peer_db draw is never reached at all.

    `refuses_to_be_asked` would raise into the housekeeping loop's own
    handler the moment `random_address` is called; nothing here catches
    that, so a clean return is the proof `_maybe_dial_more_peers`
    returned before reaching for it.
    """
    peer_db = a_peer_db_stub(is_empty=False, random_address=refuses_to_be_asked)
    manager = a_manager(peer_db=peer_db, connect=["1.2.3.4:8333"])
    asyncio.run(manager._maybe_dial_more_peers())
    assert not manager.connections
    assert not manager.pending_connections


async def _record_dns_lookup(calls: list[int], seed: str) -> None:
    """Stand in for `query_dns_seed`, recording that it was awaited.

    One shared function rather than a `spy` nested in each of the two
    tests below: the "never called" half of that pair would otherwise
    pin a line the suite can never reach and the 100% floor can never
    forgive. Sharing this one lets the positive control below cover it
    while the skip test's own `calls` stays empty.
    """
    del seed
    calls.append(1)


def _let_runs_own_coroutines_start(manager: P2pManager) -> None:
    """Return once every coroutine `run` scheduled has taken its first step.

    `run` schedules them before `run_forever`, so one scheduled from here
    once the loop is running is queued behind them, and its own result
    arriving means theirs have started: a `query_dns_seed` stand-in
    `run` scheduled has recorded its call by then. Without this, `calls`
    read the moment the loop runs can be empty where the lookup was
    scheduled and has not started yet.
    """
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), manager.loop).result(timeout=10)


def test_run_skips_the_dns_lookup_under_connect(a_manager: AManagerFactory) -> None:
    """`-connect` also stops `run` from ever scheduling `_dns_address_seed`.

    `listen=False` alongside `connect`, matching what `-connect` alone
    resolves to without an explicit `-listen=1` (`cli.py`'s own
    `build_config`) -- so this is also where "no listener under
    `-connect`" is pinned, rather than by a `wait_until_listening`,
    which holds regardless of `-connect` and so proves nothing about it.
    """
    calls: list[int] = []
    peer_db = a_peer_db_stub(
        is_empty=True,
        random_address=refuses_to_be_asked,
        query_dns_seed=partial(_record_dns_lookup, calls),
    )
    manager = a_manager(
        peer_db=peer_db,
        port=get_random_port(),
        connect=["1.2.3.4:8333"],
        listen=False,
    )
    manager.start()
    # `loop.is_running()` rather than `wait_until_listening`: nothing
    # binds under `listen=False`, so `listening` never sets and a wait
    # on it would only time out.
    wait_until(manager.loop.is_running)
    _let_runs_own_coroutines_start(manager)
    assert not manager.listening.is_set()
    assert not calls


def test_run_logs_when_a_seednode_is_ignored_under_connect(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1192: Core's own log line, `-seednode` given alongside `-connect`."""
    logged: list[Any] = []
    manager = a_manager(
        connect=["1.2.3.4:8333"],
        seednode=["5.6.7.8:8333"],
        listen=False,
    )
    monkeypatch.setattr(manager.logger, "info", logged.append)
    manager.start()
    wait_until(manager.loop.is_running)
    _let_runs_own_coroutines_start(manager)
    assert "-seednode is ignored when -connect is used" in logged


def test_run_does_not_log_it_without_a_seednode(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The positive control: `-connect` alone logs nothing about `-seednode`."""
    logged: list[Any] = []
    manager = a_manager(connect=["1.2.3.4:8333"], listen=False)
    monkeypatch.setattr(manager.logger, "info", logged.append)
    manager.start()
    wait_until(manager.loop.is_running)
    _let_runs_own_coroutines_start(manager)
    assert "-seednode is ignored when -connect is used" not in logged


@pytest.mark.parametrize("addnode_empty", [0, 2])
def test_run_warns_once_for_each_empty_addnode(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, addnode_empty: int
) -> None:
    """ISS 2248: Core's own warning, once for each value `Config` left out."""
    logged: list[Any] = []
    manager = a_manager(addnode_empty=addnode_empty, listen=False)
    monkeypatch.setattr(manager.logger, "warning", logged.append)
    manager.start()
    wait_until(manager.loop.is_running)
    _let_runs_own_coroutines_start(manager)
    assert logged.count("Ignoring empty -addnode value") == addnode_empty


def test_run_schedules_the_dns_lookup_without_connect(
    a_manager: AManagerFactory,
) -> None:
    """The positive control for the test above: without `-connect`, it runs.

    Proves the stand-in can actually observe a call at all, rather than
    the skip above passing because nothing here would ever detect one.
    """
    calls: list[int] = []
    peer_db = a_peer_db_stub(
        is_empty=True,
        random_address=refuses_to_be_asked,
        query_dns_seed=partial(_record_dns_lookup, calls),
    )
    manager = a_manager(peer_db=peer_db, port=get_random_port())
    manager.start()
    wait_until_listening(manager)
    wait_until(lambda: calls)


def test_full_outbound_count_excludes_pending_block_relay_feeler_and_addr_fetch(
    a_manager: AManagerFactory,
) -> None:
    """Core's own `GetFullOutboundConnCount`: handshaken, automatic, full relay.

    Six connections: two count, and one each of the four ways to be
    excluded -- pending (not `fSuccessfullyConnected`), block-relay,
    feeler, and addr-fetch. An inbound one is excluded through
    `automatic` alone, `create_connection` never setting that for one.
    """
    manager = a_manager(
        conns=[
            a_conn(1, automatic=True),
            a_conn(2, automatic=True),
            a_conn(3, automatic=True, block_relay=True),
            a_conn(4, automatic=True, feeler=True),
            a_conn(5, automatic=True, addr_fetch=True),
        ],
    )
    manager.pending_connections[6] = a_conn(6, automatic=True)
    assert manager._full_outbound_count() == 2


def test_wait_for_seednode_peers_is_a_noop_without_seednode(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1461: nothing given, `use_seednodes` false, no wait at all."""
    monkeypatch.setattr(asyncio, "sleep", _fails_to_sleep)
    manager = a_manager()
    asyncio.run(manager._wait_for_seednode_peers())


def test_wait_for_seednode_peers_ends_early_once_enough_peers_answer(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1461: `_SEED_OUTBOUND_CONNECTION_THRESHOLD` peers end the wait.

    Polled every `_SEEDNODE_POLL_INTERVAL`; the third poll reports
    enough peers, so this returns after three sleeps, well under
    `_SEEDNODE_TIMEOUT`.
    """
    waited: list[float] = []

    async def records_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(asyncio, "sleep", records_sleep)
    manager = a_manager(seednode=["1.2.3.4:8333"])
    counts = iter([0, 0, 2])
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: next(counts))
    asyncio.run(manager._wait_for_seednode_peers())
    assert waited == [manager_module._SEEDNODE_POLL_INTERVAL] * 3


def test_wait_for_seednode_peers_times_out_after_thirty_seconds(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1461: `_SEEDNODE_TIMEOUT` ends the wait, no peer ever enough.

    `_full_outbound_count` stubbed at 0 throughout: the wait ends on
    its own elapsed time, `_SEEDNODE_TIMEOUT` divided by
    `_SEEDNODE_POLL_INTERVAL` polls plus the one that crosses it.
    """
    waited: list[float] = []

    async def records_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(asyncio, "sleep", records_sleep)
    manager = a_manager(seednode=["1.2.3.4:8333"])
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: 0)
    asyncio.run(manager._wait_for_seednode_peers())
    expected_polls = (
        int(manager_module._SEEDNODE_TIMEOUT / manager_module._SEEDNODE_POLL_INTERVAL)
        + 1
    )
    assert waited == [manager_module._SEEDNODE_POLL_INTERVAL] * expected_polls


async def _fails_past_seednode_poll(delay: float) -> None:
    """Stand in for `asyncio.sleep`: raise past the seednode wait's own step.

    A correct `delay` (`_SEEDNODE_POLL_INTERVAL`) raises `TimeoutError`,
    aborting `_dns_address_seed` right where `_wait_for_seednode_peers`
    calls it -- proof the seednode wait ran, and ran first, is that
    exception reaching the caller rather than the DNS-seed logic past
    it ever starting. Any other `delay` is a sleep this wait would never
    ask for, so it fails loudly instead: the proof that branch is not
    vacuous is `test_fails_past_seednode_poll_fails_on_an_unexpected_delay`
    below.
    """
    if delay != manager_module._SEEDNODE_POLL_INTERVAL:
        pytest.fail(f"asyncio.sleep awaited with an unexpected delay {delay!r}")
    raise TimeoutError


def test_fails_past_seednode_poll_fails_on_an_unexpected_delay() -> None:
    """The positive control: a wrong delay raises through `pytest.fail`."""
    with pytest.raises(pytest.fail.Exception, match="unexpected delay"):
        asyncio.run(
            _fails_past_seednode_poll(manager_module._DNS_SEEDS_DELAY_FEW_PEERS)
        )


def test_dns_address_seed_waits_for_seednode_peers_first(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1461: `_dns_address_seed` calls the seednode wait before anything.

    `use_seednodes` true and `_full_outbound_count` always under the
    threshold: `asyncio.sleep` patched to `_fails_past_seednode_poll`,
    since only the seednode wait (above) is meant to run before this
    returns.
    """
    monkeypatch.setattr(asyncio, "sleep", _fails_past_seednode_poll)
    manager = a_manager(seednode=["1.2.3.4:8333"])
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: 0)
    with pytest.raises(TimeoutError):
        asyncio.run(manager._dns_address_seed())


def test_dns_address_seed_queues_the_seed_query_dns_seed_returns(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1284: a seed `query_dns_seed` could not answer is addr-fetched.

    `_dns_address_seed` is what `run` schedules in place of
    `query_dns_seed` directly: it is this wrapper's own job to queue
    what that coroutine returns into `_addr_fetches`, on the chain's own
    port -- regtest's `18444` here, and not `8333`. `RegTest`'s own one
    seed, `dummySeed.invalid.`, is what `node.chain.addresses` gives it
    to ask (`chains.py`).
    """

    async def answers_nothing_for(seed: str) -> str:
        return seed

    peer_db = a_peer_db_stub(query_dns_seed=answers_nothing_for)
    manager = a_manager(peer_db=peer_db)
    asyncio.run(manager._dns_address_seed())
    assert list(manager._addr_fetches) == [("dummySeed.invalid.", 18444)]


def test_dns_address_seed_waits_for_setnetworkactive_reactivation(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's wait ahead of every seed query while `!fNetworkActive`.

    `ThreadDNSAddressSeed` logs once and polls once a second until the
    network is active again, before it asks the seed
    (`src/net.cpp:2397-2401`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag). `asyncio.sleep` is patched to that poll and reactivates the
    network on its second call, so the log line is shown to come once
    per wait rather than once per poll.

    `query_dns_seed` asserts `network_active` rather than only being
    reached: with the wait removed, the seed would still be asked once,
    while inactive.
    """
    asked: list[str] = []
    polls: list[float] = []

    async def query_dns_seed(seed: str) -> None:
        assert manager.network_active, "asked while still inactive"
        asked.append(seed)

    async def two_polls_then_reactivate(delay: float) -> None:
        polls.append(delay)
        if len(polls) == 2:
            manager.network_active = True

    peer_db = a_peer_db_stub(query_dns_seed=query_dns_seed)
    manager = a_manager(peer_db=peer_db)
    logged, record = log_recorder()
    monkeypatch.setattr(manager.logger, "info", record)
    manager.network_active = False
    monkeypatch.setattr(asyncio, "sleep", two_polls_then_reactivate)
    asyncio.run(manager._dns_address_seed())
    assert asked == ["dummySeed.invalid."]
    assert polls == [1, 1]
    assert (
        logged.count("Waiting for network to be reactivated before querying DNS seeds.")
        == 1
    )


def test_dns_address_seed_shuffles_the_chains_seeds(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: Core's own `std::shuffle(seeds.begin(), seeds.end(), rng)`.

    A chain double with two seeds, `secrets.SystemRandom.shuffle`
    patched to reverse rather than to leave its argument alone: the
    query order this records is the reversed one, not the chain's own,
    which a shuffle that ran on a copy rather than on this list itself
    would leave undetected.
    """
    asked: list[str] = []

    async def records(seed: str) -> None:
        asked.append(seed)

    def reverse(self: object, values: list[str]) -> None:
        del self
        values.reverse()

    monkeypatch.setattr(secrets.SystemRandom, "shuffle", reverse)
    peer_db = a_peer_db_stub(query_dns_seed=records)
    manager = a_manager(peer_db=peer_db)
    manager.node.chain.addresses = ["one.example", "two.example"]
    asyncio.run(manager._dns_address_seed())
    assert asked == ["two.example", "one.example"]


async def _fails_to_sleep(delay: float) -> None:
    """Stand in for `asyncio.sleep`, refusing to be awaited at all.

    Shared by the two "asks at once" tests below, each of which patches
    `asyncio.sleep` to this and expects it never to be reached: a `fails`
    nested in each of them would otherwise pin a line the suite can
    never reach and the 100% floor can never forgive, the same shape
    `_record_dns_lookup`'s own docstring already argues. The proof this
    is not vacuous is `test_fails_to_sleep_raises_if_awaited` below.
    """
    del delay
    pytest.fail("asyncio.sleep was awaited where nothing here should wait")


def test_fails_to_sleep_raises_if_awaited() -> None:
    """The positive control: `_fails_to_sleep` actually raises, awaited."""
    with pytest.raises(pytest.fail.Exception, match=r"asyncio\.sleep was awaited"):
        asyncio.run(_fails_to_sleep(0))


async def _fails_to_query_seed(seed: str) -> None:
    """Stand in for `query_dns_seed`, refusing to be awaited at all.

    Used below where `_dns_address_seed` returns before ever asking a
    seed: a `records` appending to a list nobody then inspects except
    via `== []` would otherwise pin a body the suite can never reach,
    the same shape `_fails_to_sleep` above already argues. The proof
    this is not vacuous is `test_fails_to_query_seed_raises_if_awaited`.
    """
    pytest.fail(f"query_dns_seed was awaited with {seed!r} where nothing should ask")


def test_fails_to_query_seed_raises_if_awaited() -> None:
    """The positive control: `_fails_to_query_seed` actually raises, awaited."""
    with pytest.raises(pytest.fail.Exception, match=r"query_dns_seed was awaited"):
        asyncio.run(_fails_to_query_seed("one.example"))


def test_dns_address_seed_asks_every_seed_at_once_under_an_empty_table(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: `peer_db.size` zero skips the wait, as Core's own does.

    `asyncio.sleep` patched to `_fails_to_sleep`: an empty table is
    Core's own "query all" case (`seeds_right_now = seeds.size()`), so
    nothing here waits at all, over four seeds and three batches' worth
    of boundaries.
    """
    asked: list[str] = []

    async def records(seed: str) -> None:
        asked.append(seed)

    monkeypatch.setattr(asyncio, "sleep", _fails_to_sleep)
    monkeypatch.setattr(secrets.SystemRandom, "shuffle", lambda self, values: None)
    peer_db = a_peer_db_stub(query_dns_seed=records, size=0)
    manager = a_manager(peer_db=peer_db)
    manager.node.chain.addresses = [
        "one.example",
        "two.example",
        "three.example",
        "four.example",
    ]
    asyncio.run(manager._dns_address_seed())
    assert asked == ["one.example", "two.example", "three.example", "four.example"]


def test_dns_address_seed_asks_every_seed_at_once_under_forcednsseed(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: `-forcednsseed` skips the wait even with a non-empty table."""
    asked: list[str] = []

    async def records(seed: str) -> None:
        asked.append(seed)

    monkeypatch.setattr(asyncio, "sleep", _fails_to_sleep)
    monkeypatch.setattr(secrets.SystemRandom, "shuffle", lambda self, values: None)
    peer_db = a_peer_db_stub(query_dns_seed=records, size=1)
    manager = a_manager(peer_db=peer_db, forcednsseed=True)
    manager.node.chain.addresses = ["one.example", "two.example"]
    asyncio.run(manager._dns_address_seed())
    assert asked == ["one.example", "two.example"]


def test_dns_address_seed_waits_between_batches_of_three(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: a non-empty table waits `_DNS_SEEDS_DELAY_FEW_PEERS` a batch.

    Five seeds, `_DNS_SEEDS_TO_QUERY_AT_ONCE` (3) of them asked before
    the first wait: the wait itself is recorded rather than really
    slept, and `_full_outbound_count` stubbed at 0 so neither wait ends
    early.
    """
    asked: list[str] = []
    waited: list[float] = []

    async def records(seed: str) -> None:
        asked.append(seed)

    async def records_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(asyncio, "sleep", records_sleep)
    monkeypatch.setattr(secrets.SystemRandom, "shuffle", lambda self, values: None)
    peer_db = a_peer_db_stub(query_dns_seed=records, size=1)
    manager = a_manager(peer_db=peer_db)
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: 0)
    manager.node.chain.addresses = [
        "one.example",
        "two.example",
        "three.example",
        "four.example",
        "five.example",
    ]
    asyncio.run(manager._dns_address_seed())
    assert asked == [
        "one.example",
        "two.example",
        "three.example",
        "four.example",
        "five.example",
    ]
    assert waited == [manager_module._DNS_SEEDS_DELAY_FEW_PEERS] * 2


def test_dns_address_seed_uses_the_longer_wait_past_the_peer_threshold(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: `_DNS_SEEDS_DELAY_PEER_THRESHOLD` addresses up waits 5 minutes.

    Slept in `_DNS_SEEDS_DELAY_FEW_PEERS`-second steps, so the total
    across every step is what is checked, rather than one sleep of the
    whole length.
    """
    waited: list[float] = []

    async def answers_nothing(seed: str) -> str:
        return seed

    async def records_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(asyncio, "sleep", records_sleep)
    monkeypatch.setattr(secrets.SystemRandom, "shuffle", lambda self, values: None)
    peer_db = a_peer_db_stub(
        query_dns_seed=answers_nothing,
        size=manager_module._DNS_SEEDS_DELAY_PEER_THRESHOLD,
    )
    manager = a_manager(peer_db=peer_db)
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: 0)
    manager.node.chain.addresses = ["one.example"]
    asyncio.run(manager._dns_address_seed())
    assert sum(waited) == manager_module._DNS_SEEDS_DELAY_MANY_PEERS


def test_dns_address_seed_ends_early_once_enough_outbound_peers_answer(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: `_SEED_OUTBOUND_CONNECTION_THRESHOLD` peers end a wait early.

    A single seed with the table past `_DNS_SEEDS_DELAY_PEER_THRESHOLD`,
    so its one wait is `_DNS_SEEDS_DELAY_MANY_PEERS` long, slept in
    several `_DNS_SEEDS_DELAY_FEW_PEERS`-second steps: the second of
    them reports enough peers, so this returns without ever asking the
    seed -- `query_dns_seed` patched to `_fails_to_query_seed`, which
    would fail loudly if it ever ran.
    """
    calls: list[float] = []

    async def records_sleep(delay: float) -> None:
        calls.append(delay)

    monkeypatch.setattr(asyncio, "sleep", records_sleep)
    monkeypatch.setattr(secrets.SystemRandom, "shuffle", lambda self, values: None)
    peer_db = a_peer_db_stub(
        query_dns_seed=_fails_to_query_seed,
        size=manager_module._DNS_SEEDS_DELAY_PEER_THRESHOLD,
    )
    manager = a_manager(peer_db=peer_db)
    counts = iter([0, 2])
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: next(counts))
    manager.node.chain.addresses = ["one.example"]
    asyncio.run(manager._dns_address_seed())
    assert len(calls) == 2


class _PeerDbSizeDrops:
    """A `peer_db` double whose `size` answers the next of `sizes` each read.

    A real `PeerDB.size` is not cached: `_dns_address_seed` reads it
    fresh at every batch boundary, so a value that drops between two of
    those reads -- the table losing its last row while this coroutine's
    own wait sleeps, on the same event loop -- answers `0` where the
    boundary before it answered more, without the table ever having
    started empty (ISS 1265).
    """

    def __init__(self, sizes: list[int], query_dns_seed: object) -> None:
        self._sizes = sizes
        self.query_dns_seed = query_dns_seed

    @property
    def size(self) -> int:
        return self._sizes.pop(0)


def test_dns_address_seed_skips_a_later_waits_size_check_dropping_to_zero(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: `peer_db.size` read fresh at each boundary's wait-or-not check.

    Four seeds, batches of three: `_dns_address_seed`'s own two upfront
    reads (`ask_all_at_once`, then the wait's length, computed once)
    account for the first two of `sizes`; the third is the first
    batch's boundary's own `size > 0` check, non-zero, waiting
    `_DNS_SEEDS_DELAY_FEW_PEERS` once; the fourth is the second batch's
    boundary's own `size > 0` check, finding `0` and skipping the wait
    -- still querying that batch's own seed -- rather than raising or
    waiting on a table it never started at.
    """
    asked: list[str] = []

    async def records(seed: str) -> None:
        asked.append(seed)

    waited: list[float] = []

    async def records_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(asyncio, "sleep", records_sleep)
    monkeypatch.setattr(secrets.SystemRandom, "shuffle", lambda self, values: None)
    peer_db = _PeerDbSizeDrops([1, 1, 1, 0], records)
    manager = a_manager(peer_db=peer_db)
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: 0)
    manager.node.chain.addresses = [
        "one.example",
        "two.example",
        "three.example",
        "four.example",
    ]
    asyncio.run(manager._dns_address_seed())
    assert asked == ["one.example", "two.example", "three.example", "four.example"]
    assert waited == [manager_module._DNS_SEEDS_DELAY_FEW_PEERS]


class _PeerDbSizeSequence:
    """A `peer_db` double whose `size` walks `sizes`, clamped at the end.

    Unlike `_PeerDbSizeDrops` above, a read past the end of `sizes`
    repeats its last entry rather than raising: this stands in for a
    table that keeps growing past `_DNS_SEEDS_DELAY_PEER_THRESHOLD`
    once seeds start answering, and stays meaningful however many times
    a given revision of `_dns_address_seed` happens to read `size`.
    """

    def __init__(self, sizes: list[int], query_dns_seed: object) -> None:
        self._sizes = sizes
        self._read = -1
        self.query_dns_seed = query_dns_seed

    @property
    def size(self) -> int:
        self._read = min(self._read + 1, len(self._sizes) - 1)
        return self._sizes[self._read]


def test_dns_address_seed_wait_length_is_fixed_once_at_entry(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1265: crossing the peer threshold mid-run keeps the short wait.

    Six seeds, two batch boundaries: `peer_db.size` starts under
    `_DNS_SEEDS_DELAY_PEER_THRESHOLD` and is past it by the second
    boundary, as a real answered seed growing the table during the
    first wait would leave it. Core's own `seeds_wait_time` is a
    `const std::chrono::seconds` read once before its loop
    (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag), so
    both waits recorded here are `_DNS_SEEDS_DELAY_FEW_PEERS` -- a
    recomputation at the second boundary would answer
    `_DNS_SEEDS_DELAY_MANY_PEERS` instead.
    """
    asked: list[str] = []

    async def records(seed: str) -> None:
        asked.append(seed)

    waited: list[float] = []

    async def records_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(asyncio, "sleep", records_sleep)
    monkeypatch.setattr(secrets.SystemRandom, "shuffle", lambda self, values: None)
    peer_db = _PeerDbSizeSequence(
        [1, 1, manager_module._DNS_SEEDS_DELAY_PEER_THRESHOLD],
        records,
    )
    manager = a_manager(peer_db=peer_db)
    monkeypatch.setattr(manager, "_full_outbound_count", lambda: 0)
    manager.node.chain.addresses = [
        "one.example",
        "two.example",
        "three.example",
        "four.example",
        "five.example",
        "six.example",
    ]
    asyncio.run(manager._dns_address_seed())
    assert asked == [
        "one.example",
        "two.example",
        "three.example",
        "four.example",
        "five.example",
        "six.example",
    ]
    assert waited == [manager_module._DNS_SEEDS_DELAY_FEW_PEERS] * 2


def test_maybe_add_seednode_is_a_noop_without_seednodes(
    a_manager: AManagerFactory,
) -> None:
    """Nothing given: nothing queued, whatever `peer_db` holds."""
    manager = a_manager(peer_db=a_peer_db_stub(is_empty=True))
    manager._maybe_add_seednode()
    assert not manager._addr_fetches


def test_maybe_add_seednode_queues_the_first_value_at_once_when_peer_db_is_empty(
    a_manager: AManagerFactory,
) -> None:
    """Core's own `add_addr_fetch` initial value: `peer_db` empty, no wait."""
    manager = a_manager(
        peer_db=a_peer_db_stub(is_empty=True),
        seednode=["1.2.3.4", "5.6.7.8"],
    )
    manager._arm_dial_loop()
    manager._maybe_add_seednode()
    assert list(manager._addr_fetches) == [("5.6.7.8", RegTest().port)]
    assert manager._seednodes == [("1.2.3.4", RegTest().port)]


def test_maybe_add_seednode_waits_when_peer_db_already_holds_something(
    a_manager: AManagerFactory,
) -> None:
    """`peer_db` non-empty when the dial loop starts: the timer gates it."""
    manager = a_manager(peer_db=a_peer_db_stub(is_empty=False), seednode=["1.2.3.4"])
    manager._arm_dial_loop()
    manager._maybe_add_seednode()
    assert not manager._addr_fetches
    assert manager._seednodes == [("1.2.3.4", RegTest().port)]


def test_maybe_add_seednode_waits_the_interval_between_two_values(
    a_manager: AManagerFactory,
) -> None:
    """Core's own `ADD_NEXT_SEEDNODE`: one value per ten seconds, not sooner."""
    manager = a_manager(
        peer_db=a_peer_db_stub(is_empty=True),
        seednode=["1.2.3.4", "5.6.7.8"],
    )
    manager._arm_dial_loop()
    manager._maybe_add_seednode()
    manager._maybe_add_seednode()
    assert list(manager._addr_fetches) == [("5.6.7.8", RegTest().port)]
    manager._next_seednode_at = 0.0
    manager._maybe_add_seednode()
    assert list(manager._addr_fetches) == [
        ("5.6.7.8", RegTest().port),
        ("1.2.3.4", RegTest().port),
    ]
    assert not manager._seednodes


def test_maybe_add_seednode_does_not_fire_early_when_the_loop_starts_late(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1192: a slow start must not pre-expire the timer.

    Build the manager, let real wall-clock time pass before the dial
    loop's own `_arm_dial_loop` ever runs -- as a slow `Node.__init__`
    would -- and only then call `_maybe_add_seednode` for the first
    time. With `peer_db` already holding something, `_next_seednode_at`
    anchored to construction time in `__init__` would let fifteen
    seconds of delay alone expire the ten-second
    `_ADD_SEEDNODE_INTERVAL` timer before the loop's first pass, queuing
    a value immediately where Core's own drip-feed would still wait.
    """
    manager = a_manager(
        peer_db=a_peer_db_stub(is_empty=False),
        seednode=["1.2.3.4", "5.6.7.8"],
    )
    time.sleep(15)
    manager._arm_dial_loop()
    manager._maybe_add_seednode()
    assert not manager._addr_fetches
    assert manager._seednodes == [
        ("1.2.3.4", RegTest().port),
        ("5.6.7.8", RegTest().port),
    ]


def test_maybe_add_seednode_stops_once_full_relay_meets_the_threshold(
    a_manager: AManagerFactory,
) -> None:
    """Core's own `SEED_OUTBOUND_CONNECTION_THRESHOLD`: two, and it stops."""
    conns = automatic_conns(2, 0)
    manager = a_manager(
        conns, peer_db=a_peer_db_stub(is_empty=True), seednode=["1.2.3.4"]
    )
    manager._seednode_addr_fetch_due = False
    manager._next_seednode_at = 0.0
    manager._maybe_add_seednode()
    assert not manager._addr_fetches
    assert manager._seednodes == [("1.2.3.4", RegTest().port)]


def test_process_addr_fetch_is_a_noop_on_an_empty_queue(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing to pop, nothing dialled: `dial` itself would fail the test."""
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    manager = a_manager()
    asyncio.run(manager._process_addr_fetch())
    assert not manager.connections
    assert not manager.pending_connections


def test_process_addr_fetch_refuses_past_the_shared_pool(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`reserve_automatic_slot` is checked before the dial, past the pool.

    Core's own `ProcessAddrFetch` takes the same `semOutbound` grant
    every other automatic dial does (`CountingSemaphoreGrant<>
    grant(*semOutbound, /*fTry=*/true)`, `src/net.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag), and gives up quietly
    where none is free rather than dialling anyway. `dial` itself would
    fail this test if reached, the same proof
    `test_process_addr_fetch_is_a_noop_on_an_empty_queue` above uses;
    the queue entry still leaves the queue, Core's own `pszDest` gone
    whether or not it connects. `get_running_loop` is patched to a
    `_NamedLoop` that resolves `seed.example` rather than leaving the
    real resolver to fail it first: unpatched, `getaddrinfo` itself
    refuses that reserved TLD, reaching `dial` exactly as little as the
    reservation check would, so a `.example` host alone would pass this
    test whether or not the check it is for still ran.

    `dial` records the call rather than only raising: `_process_addr_fetch`
    wraps its own dial in a blanket `except Exception`, so a `dial` that
    only raised would have its own failure swallowed right there and
    this test would pass exactly as wrongly as it would asserting
    nothing at all -- `dialled` is read after, past that same `except`,
    so nothing here depends on what it does with what `dial` raises.
    """
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    dialled: list[str] = []

    async def spy_dial(address: NetworkAddressV2) -> NoReturn:
        dialled.append(str(address))  # pragma: no cover -- refused before any dial
        raise AssertionError  # pragma: no cover -- refused before any dial

    monkeypatch.setattr(manager_module, "dial", spy_dial)
    full = [a_conn(i, automatic=True) for i in range(11)]
    manager = a_manager(full)
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert not dialled
    assert not manager.pending_connections


def test_process_addr_fetch_skips_a_queued_host_already_held_by_name(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`AlreadyConnectedToHost(pszDest)`: refused before any resolve.

    Core's own check runs on the unresolved string alone
    (`OpenNetworkConnection`, `src/net.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag), so a queued host already
    held by name never reaches the resolver at all -- unlike the two
    post-resolve checks below, which see every candidate an already-held
    endpoint could still hide behind.
    """

    class _FailsIfResolved:
        async def getaddrinfo(self, host: str, port: int, **kwargs: object) -> NoReturn:
            # unreached unless the pre-resolve name check above is skipped
            pytest.fail("resolved a name already held")  # pragma: no cover -- see above

    held = a_conn(1, addr_name="seed.example")
    monkeypatch.setattr(asyncio, "get_running_loop", _FailsIfResolved)
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    manager = a_manager([held])
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert list(manager.connections) == [1]
    assert not manager.pending_connections


def test_process_addr_fetch_resolves_a_queued_host_held_by_no_connection(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection held by a different name does not block the resolve.

    ISS 1493: the queued `dest`, `"seed.example"`, names no port; `18444`
    is only `default_port`, kept apart from `addr_name`, which
    `test_process_addr_fetch_keeps_a_port_when_the_dest_names_one`
    (below) is the positive of.
    """
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    held = a_conn(1, addr_name="other.example")
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager([held])
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": True,
            "addr_name": "seed.example",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_process_addr_fetch_keeps_a_port_when_the_dest_names_one(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1493: a `-seednode` spec naming its own port keeps it on `addr_name`.

    `_seednodes` (`__init__`) queues `(spec, node.chain.port)` from
    `config.seednode_args` -- the raw spec, `default_port` only a
    fallback -- so a spec naming `9999` reaches `addr_name` with it,
    `default_port` unused.
    """
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager()
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    manager._addr_fetches.append(("seed.example:9999", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": True,
            "addr_name": "seed.example:9999",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_process_addr_fetch_drops_the_entry_when_the_name_resolves_to_nothing(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `gaierror` leaves the entry consumed and dials nothing."""

    class FailingLoop:
        async def getaddrinfo(self, host: str, port: int, **kwargs: object) -> NoReturn:
            err = socket.gaierror("no such host")
            raise err

    monkeypatch.setattr(asyncio, "get_running_loop", FailingLoop)
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    manager = a_manager()
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert not manager.connections
    assert not manager.pending_connections


class _NamedLoop:
    """A `getaddrinfo` stand-in answering fixed IPs for any host asked."""

    def __init__(self, ips: list[str]) -> None:
        self.ips = ips

    async def getaddrinfo(
        self, host: str, port: int, **kwargs: object
    ) -> list[tuple[None, None, None, None, tuple[str, int]]]:
        return [(None, None, None, None, (ip, port)) for ip in self.ips]


def test_process_addr_fetch_refuses_an_invalid_resolved_address(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sole answer under Core's own internal-marker prefix dials nothing.

    ISS 1466: `is_internal` (`_legacy_ipv6` reading the answer as
    `CNetAddr` would) drops it before the candidate list is even built,
    matching `LookupIntern`'s own collection-time filter
    (`src/netbase.cpp:144-168`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag) -- the later `is_valid` pass, which would refuse it too, never
    gets the chance to.
    """
    monkeypatch.setattr(
        asyncio, "get_running_loop", lambda: _NamedLoop(["fd6b:88c0:8724::1"])
    )
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    manager = a_manager()
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert not manager.connections
    assert not manager.pending_connections


class _NoShuffle:
    """Stand in for `secrets.SystemRandom`, leaving a list's order alone."""

    def shuffle(self, x: list[object]) -> None:
        return


def test_process_addr_fetch_never_dials_a_valid_candidate_ahead_of_an_invalid_one(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later answer's invalidity aborts the whole attempt, dial included.

    `ConnectNode` validates and checks every resolved answer, in the
    order `Lookup` (shuffled) gave it, before dialling any of them, and
    returns on the first either check refuses -- so a dialable answer
    ahead of a bad one in that same order is never reached, exactly as
    one behind it never would be (`src/net.cpp:411-431`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag). The bad answer is a
    documentation-range one (RFC3849, `2001:db8::/32`) rather than an
    internal one: ISS 1466's `is_internal` filter drops an internal
    answer before this pass ever runs, so it cannot reach this check at
    all, and this test wants an answer that does.
    """
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)  # pragma: no cover -- aborted before any dial

    monkeypatch.setattr(secrets, "SystemRandom", _NoShuffle)
    monkeypatch.setattr(
        asyncio,
        "get_running_loop",
        lambda: _NamedLoop(["1.2.3.4", "2001:db8::1"]),
    )
    monkeypatch.setattr(manager_module, "dial", records)
    manager = a_manager()
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not dialled
    assert not manager._addr_fetches
    assert not manager.connections
    assert not manager.pending_connections


def test_process_addr_fetch_never_dials_a_valid_candidate_ahead_of_a_held_one(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later answer already connected aborts the whole attempt too.

    Same abort-before-any-dial rule as the invalid case above, this
    time on `AlreadyConnectedToAddressPort` rather than `IsValid`.
    """
    held = a_conn(1, address=peer_address("5.6.7.8", 18444))
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)  # pragma: no cover -- aborted before any dial

    monkeypatch.setattr(secrets, "SystemRandom", _NoShuffle)
    monkeypatch.setattr(
        asyncio, "get_running_loop", lambda: _NamedLoop(["1.2.3.4", "5.6.7.8"])
    )
    monkeypatch.setattr(manager_module, "dial", records)
    manager = a_manager([held])
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not dialled
    assert not manager._addr_fetches
    assert list(manager.connections) == [1]
    assert not manager.pending_connections


def test_process_addr_fetch_skips_a_candidate_already_connected(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ConnectNode`'s `AlreadyConnectedToAddressPort`, read after resolving."""
    held = a_conn(1, address=peer_address("1.2.3.4", 18444))
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["1.2.3.4"]))
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    manager = a_manager([held])
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert list(manager.connections) == [1]
    assert not manager.pending_connections


def test_process_addr_fetch_dials_and_marks_the_connection_addr_fetch(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resolved candidate not already held is dialled and connected."""
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager()
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": True,
            "addr_name": "seed.example",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_process_addr_fetch_tries_the_next_candidate_when_the_first_never_connects(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first candidate's own dial answering `None` does not end the pass."""
    ours, theirs = socket.socketpair()
    tried: list[str] = []

    async def only_the_second_connects(
        address: NetworkAddressV2,
        scope_id: int = 0,
    ) -> socket.socket | None:
        tried.append(str(address.address))
        return None if len(tried) == 1 else ours

    monkeypatch.setattr(
        asyncio, "get_running_loop", lambda: _NamedLoop(["1.1.1.1", "2.2.2.2"])
    )
    monkeypatch.setattr(manager_module, "dial", only_the_second_connects)
    made: list[dict[str, Any]] = []
    manager = a_manager()
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert len(tried) == 2
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": True,
            "addr_name": "seed.example",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_process_addr_fetch_gives_up_when_no_candidate_connects(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every resolved candidate answering `None` ends the pass quietly.

    `ConnectNode` tries every shuffled answer and returns once the list
    is exhausted, connected or not; nothing here names a peer left over
    to try again, `ADDR_FETCH` having no retry of its own
    (btclib-org/btclib-node#1284).
    """

    async def never_connects(address: NetworkAddressV2, scope_id: int = 0) -> None:
        return None

    monkeypatch.setattr(
        asyncio, "get_running_loop", lambda: _NamedLoop(["1.1.1.1", "2.2.2.2"])
    )
    monkeypatch.setattr(manager_module, "dial", never_connects)
    manager = a_manager()
    monkeypatch.setattr(manager, "create_connection", refuses_to_be_asked)
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert not manager._addr_fetches
    assert not manager.connections
    assert not manager.pending_connections


def test_process_addr_fetch_logs_and_continues_on_a_dial_that_raises(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dial that raises is logged, like every other housekeeping step.

    `_open_addr_fetches` never awaits this coroutine's own future, so
    an exception left unhandled would end its loop.
    """
    logged: list[str] = []
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["1.2.3.4"]))
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert logged


def test_manage_connections_does_not_touch_the_addr_fetch_queue(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1366: a pass of `manage_connections` never reaches `_addr_fetches`.

    `async_connect_host` hangs on an `Event` nothing ever sets, standing
    in for a slow `getaddrinfo` or a slow `dial`; `_process_addr_fetch`
    pops its entry before ever reaching that await, so a
    `manage_connections` pass calling it would drain the queue even
    while stuck. Nothing here ever runs `_open_addr_fetches`, the loop
    that owns the queue (#1366) -- `one_pass` alone, on
    `manage_connections`, is the whole scenario.
    """
    manager = a_manager()
    manager._addr_fetches.append(("seed.example", 18444))
    gate = asyncio.Event()

    async def hangs(
        host: str, port: int, *, addr_fetch: bool = False, use_v2transport: bool
    ) -> None:
        await gate.wait()  # pragma: no cover -- unreached, which is the assertion

    monkeypatch.setattr(manager, "async_connect_host", hangs)
    assert asyncio.run(one_pass(manager)) is True
    assert list(manager._addr_fetches) == [("seed.example", 18444)]


def test_zero_max_connections_turns_off_the_dns_lookup(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1066: `max_connections=0` seeds nothing, as `-connect` does not."""
    assert a_manager(max_connections=0).use_dns_seed is False
    assert a_manager().use_dns_seed is True
    assert a_manager(connect=["1.2.3.4:8333"]).use_dns_seed is False


def test_run_skips_the_dns_lookup_at_zero_max_connections(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1066: `run` never schedules `_dns_address_seed` at zero.

    `listen=False` beside it, what `-maxconnections=0` alone resolves to
    (`cli.py`'s own `build_config`);
    `test_run_schedules_the_dns_lookup_without_connect` above is the
    positive control that the stand-in sees a call.
    """
    calls: list[int] = []
    peer_db = a_peer_db_stub(
        is_empty=True,
        random_address=refuses_to_be_asked,
        query_dns_seed=partial(_record_dns_lookup, calls),
    )
    manager = a_manager(
        peer_db=peer_db, port=get_random_port(), listen=False, max_connections=0
    )
    manager.start()
    wait_until(manager.loop.is_running)
    _let_runs_own_coroutines_start(manager)
    assert not manager.listening.is_set()
    assert not calls


def test_listen_false_binds_nothing_but_still_dials(a_manager: AManagerFactory) -> None:
    """`listen=False`: no bound socket, and the explicit dial still works.

    `-connect` alone resolves to exactly this combination
    (`cli.py`'s own `build_config`): `_open_connect_peers` (below)
    dials every `config.connect` peer regardless of `listen`, so a
    manager with `listen=False` has to still be able to reach one --
    dialled here at a second, ordinary manager that is listening, since
    one with `listen=False` has nothing of its own to dial back into.
    """
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager(connect=[f"127.0.0.1:{target_port}"], listen=False)
    try:
        wait_until_listening(target)
        # `-listen=0` is not a failure to listen: nothing to wait for
        assert dialer.start_listener()
        wait_until(dialer.loop.is_running)
        assert not dialer.listening.is_set()
        dialer.connect(peer_address("127.0.0.1", target_port))
        wait_until(lambda: dialer.pending_connections)
        wait_until(lambda: target.pending_connections)
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


def test_connect_and_explicit_listen_binds_and_dials(
    a_manager: AManagerFactory,
) -> None:
    """`-connect` plus `-listen=1`: both a bound socket and a working dial.

    The explicit override case: `connect` set and `listen` left at its
    own default `True` rather than the `False` `-connect` alone would
    resolve to.
    """
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager(connect=[f"127.0.0.1:{target_port}"])
    try:
        wait_until_listening(target)
        # returns once bound, with nothing left to wait for
        assert dialer.start_listener()
        assert dialer.listening.is_set()
        dialer.connect(peer_address("127.0.0.1", target_port))
        wait_until(lambda: dialer.pending_connections)
        wait_until(lambda: target.pending_connections)
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


class _LoopStoppedError(Exception):
    """Raised by `run_a_manual_loop`'s sleep to end a loop that never ends."""


def run_a_manual_loop(
    loop: Callable[[], Coroutine[Any, Any, None]],
    manager: P2pManager,
    monkeypatch: pytest.MonkeyPatch,
    sleeps: int,
    v2: list[bool] | None = None,
) -> tuple[list[tuple[str, int]], list[float]]:
    """Run one of the manual-peer loops until its `sleeps`-th sleep.

    Answer what it dialled, through `async_connect_host`, and how long
    each sleep was, in order. `v2` is given the `use_v2transport` of each
    dial.
    """
    dialled: list[tuple[str, int]] = []
    slept: list[float] = []

    async def record_dial(host: str, port: int, *, use_v2transport: bool) -> None:
        dialled.append((host, port))
        if v2 is not None:
            v2.append(use_v2transport)

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == sleeps:
            raise _LoopStoppedError

    monkeypatch.setattr(manager, "async_connect_host", record_dial)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(_LoopStoppedError):
        asyncio.run(loop())
    return dialled, slept


def test_the_connect_loop_dials_each_peer_every_pass(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1316: `ThreadOpenConnections`' `-connect` arm and its sleeps.

    After the n-th pass each address is followed by `min(n, 10)` sleeps
    of 500 ms, and the list by one more. Each spec names its own port,
    `8333`, distinct from regtest's own -- `_open_connect_peers` still
    dials with `node.chain.port` as `default_port` (ISS 1493: `dest`
    alone, not a re-derived pair, is what carries a spec's own port
    through to `addr_name`).
    """
    peers = ["1.2.3.4:8333", "peer.example:8333"]
    manager = a_manager(connect=peers)
    dialled, slept = run_a_manual_loop(
        manager._open_connect_peers, manager, monkeypatch, 3 * 12
    )
    assert dialled == [(spec, RegTest().port) for spec in peers] * 12
    steps = [0.5 * min(n, 10) for n in range(12)]
    assert slept == [x for step in steps for x in (step, step, 0.5)]


def test_add_added_peer_grows_the_list_once(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1350: `add_added_peer` appends, and refuses the same string twice."""
    manager = a_manager()
    assert manager.add_added_peer("1.2.3.4:9999") is True
    assert manager._added_peers == {"1.2.3.4:9999": False}
    assert manager.add_added_peer("1.2.3.4:9999") is False
    assert manager._added_peers == {"1.2.3.4:9999": False}


def test_add_added_peer_refuses_the_same_resolved_literal(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1350: two literal spellings of one endpoint are one entry.

    Core's own `AddNode` refuses a second literal address that resolves
    (`LookupNumeric`) to the one an existing entry already does; a name
    is compared as text alone.
    """
    manager = a_manager()
    assert manager.add_added_peer("1.2.3.4") is True
    assert manager.add_added_peer(f"1.2.3.4:{RegTest().port}") is False
    assert manager.add_added_peer("1.2.3.4:9999") is True
    assert manager.add_added_peer("example.com") is True
    assert manager.add_added_peer("example.com:9999") is True
    assert set(manager._added_peers) == {
        "1.2.3.4",
        "1.2.3.4:9999",
        "example.com",
        "example.com:9999",
    }


def test_add_added_peer_accepts_a_value_with_an_out_of_range_port(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1350: an unparsable port does not stop `AddNode`.

    Core's `LookupNumeric` never raises on an unparsable spec, only
    answers an invalid `CService`; `_numeric_endpoint` answers `None`
    the same way, so `add_added_peer` still adds the value.
    """
    manager = a_manager()
    assert manager.add_added_peer("1.2.3.4:99999") is True
    assert manager._added_peers == {"1.2.3.4:99999": False}


def test_the_added_loop_dials_a_value_with_no_valid_port_as_a_name(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1292: a value `SplitHostPort` refuses is `tried` and dialled whole.

    Core's own dial of such a value never connects, the whole spec being
    looked up as a name, and its own loop marks `tried` and spends this
    pass's 500ms step on it before `OpenNetworkConnection` ever resolves
    its `pszDest` (`ThreadOpenAddedConnections`, `src/net.cpp`,
    at bitcoin/bitcoin@f0de87f040, the v32.1 tag): the rest of the list is
    dialled after it (btclib-org/btclib-node#1350).
    """
    manager = a_manager(addnode_args=["1.2.3.4:99999", "5.6.7.8:8333"])
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 2
    )
    assert dialled == [
        ("1.2.3.4:99999", RegTest().port),
        ("5.6.7.8:8333", RegTest().port),
    ]
    assert slept == [0.5, 0.5]


def test_the_added_loop_retries_a_list_with_no_valid_port_at_the_tried_interval(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1350: a list resolving to nothing waits `_ADDNODE_RETRY_TRIED`.

    Not `_ADDNODE_RETRY_IDLE`: Core's own loop marks `tried` on every
    `vInfo` entry a free grant reaches, whether or not it ever resolves,
    so such a list is `tried` every pass, the same as one that dialled
    for real.
    """
    manager = a_manager(addnode_args=["1.2.3.4:99999"])
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 2
    )
    assert dialled == [("1.2.3.4:99999", RegTest().port)]
    assert slept == [0.5, 60]


@pytest.mark.parametrize("spec", ["127.0.0.1:+80", "127.0.0.1:0x50", "127.0.0.1: 80"])
def test_a_spec_with_no_valid_port_is_looked_up_whole(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, spec: str
) -> None:
    """ISS 1292: `bitcoind` never connects such a peer.

    `async_connect_host` asks the resolver for the whole spec, at the
    default port, and returns when it answers nothing.
    """
    asked: list[tuple[str, int]] = []

    class _NoAnswerLoop:
        async def getaddrinfo(self, host: str, port: int, **kwargs: object) -> None:
            asked.append((host, port))
            raise socket.gaierror

    monkeypatch.setattr(asyncio, "get_running_loop", _NoAnswerLoop)
    manager = a_manager()
    asyncio.run(manager.async_connect_host(spec, RegTest().port))
    assert asked == [(spec, RegTest().port)]


_ONION_NAME = "pg6mmjiyjmcrsslvykfwnntlaru7p5svn6y2ymmju6nubxndf4pscryd.onion"
_I2P_NAME = str(SpecialAddress(BIP155Network.I2P, bytes(range(32))))


def test_add_added_peer_refuses_an_onion_name_given_twice(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1369: `LookupNumeric` reads the name as an address.

    Measured against `bitcoind` on regtest: the name, then the name with
    `:18444`, is `RPC_CLIENT_NODE_ALREADY_ADDED`, and with `:1` it is
    added.
    """
    manager = a_manager()
    assert manager.add_added_peer(_ONION_NAME) is True
    assert manager.add_added_peer(f"{_ONION_NAME}:{RegTest().port}") is False
    assert manager.add_added_peer(f"[{_ONION_NAME}]") is False
    assert manager.add_added_peer(f"{_ONION_NAME}:1") is True
    assert set(manager._added_peers) == {_ONION_NAME, f"{_ONION_NAME}:1"}


def test_add_added_peer_gives_an_i2p_name_port_zero_by_default(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1369: `GetDefaultPort` of an I2P name is `I2P_SAM31_PORT`, 0."""
    manager = a_manager()
    assert manager.add_added_peer(_I2P_NAME) is True
    assert manager.add_added_peer(f"{_I2P_NAME}:{RegTest().port}") is True
    assert manager.add_added_peer(f"{_I2P_NAME}:0") is False
    assert set(manager._added_peers) == {_I2P_NAME, f"{_I2P_NAME}:{RegTest().port}"}


def test_add_added_peer_compares_a_name_that_is_no_address_as_text(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1369: an onion name failing its checksum is a name."""
    bad = _ONION_NAME.replace("pg6m", "pg6n", 1)
    manager = a_manager()
    assert manager.add_added_peer(bad) is True
    assert manager.add_added_peer(f"{bad}:{RegTest().port}") is True


def test_add_added_peer_strips_one_pair_of_brackets_alone(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1292: `bitcoind` adds `[[1.2.3.4]]` beside `1.2.3.4`.

    `SplitHostPort` strips one pair and `LookupIntern` none, so the
    doubled form is no address, and neither is `[[::1]]:80`.
    """
    manager = a_manager()
    assert manager.add_added_peer("1.2.3.4") is True
    assert manager.add_added_peer("[[1.2.3.4]]") is True
    assert manager.add_added_peer("[::1]:80") is True
    assert manager.add_added_peer("[[::1]]:80") is True
    assert manager.add_added_peer("[1.2.3.4]") is False


def test_an_onion_or_i2p_entry_is_never_held_and_does_not_raise(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1369: no such peer is dialled, so none is held, and the loop goes on.

    `_is_held` is `False` for an address that is no IP, and
    `_open_added_peers` walks it as any other entry.
    """
    manager = a_manager(addnode_args=[_ONION_NAME, _I2P_NAME])
    assert manager._is_held(_ONION_NAME, set(), set()) is False
    assert manager._is_held(_I2P_NAME, set(), set()) is False
    dialled, _ = run_a_manual_loop(manager._open_added_peers, manager, monkeypatch, 2)
    assert dialled == [
        (_ONION_NAME, RegTest().port),
        (_I2P_NAME, RegTest().port),
    ]


def test_an_empty_host_is_not_resolved(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1608: `:80` resolves to nothing, as in `bitcoind`.

    Python's `getaddrinfo("", 80)` answers loopback on macOS.
    """
    monkeypatch.setattr(
        asyncio, "get_running_loop", lambda: pytest.fail("the resolver was asked")
    )
    manager = a_manager()
    asyncio.run(manager.async_connect_host(":80", RegTest().port))


def test_remove_added_peer_matches_the_exact_string_alone(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1350: `remove_added_peer` is Core's `RemoveAddedNode`, by text."""
    manager = a_manager(addnode_args=["1.2.3.4:9999"])
    assert manager.remove_added_peer("1.2.3.4") is False
    assert manager._added_peers == {"1.2.3.4:9999": False}
    assert manager.remove_added_peer("1.2.3.4:9999") is True
    assert manager._added_peers == {}
    assert manager.remove_added_peer("1.2.3.4:9999") is False


def test_add_added_peer_is_picked_up_by_the_dial_loop(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1350: a peer `add_added_peer` grows the list with gets dialled.

    Built with no `-addnode` at all, so the only way `_open_added_peers`
    ever sees this peer is through the mutation itself. ISS 1493: the
    dial keeps the raw spec, port included, as `dest`.
    """
    manager = a_manager()
    manager.add_added_peer("1.2.3.4:9999")
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 1
    )
    assert dialled == [("1.2.3.4:9999", RegTest().port)]
    assert slept == [0.5]


def test_remove_added_peer_stops_the_dial_loop_from_finding_it(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1350: a peer `remove_added_peer` drops is no longer dialled."""
    manager = a_manager(addnode_args=["1.2.3.4:9999"])
    manager.remove_added_peer("1.2.3.4:9999")
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 1
    )
    assert dialled == []
    assert slept == [2]


def test_the_added_loop_dials_the_peers_not_held(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1316: `ThreadOpenAddedConnections`, 500 ms apart, then 60 s.

    "Held" is read off `addr_name` for a name, as `async_connect_host`'s
    own `AlreadyConnectedToHost` check is, not off the address: a peer
    given by name is not necessarily connected on the endpoint its name
    last resolved to (btclib-org/btclib-node#1264). `peers[0]` is a
    literal IP, held by its own resolved `address` instead, Core's own
    `mapConnected` arm (btclib-org/btclib-node#1498) -- `addr_name` is
    set too, matching what a real dial through this same code would
    leave, but is not what the match is against here.
    """
    peers = ["1.2.3.4:8333", "5.6.7.8:8333", "peer.example:8333"]
    held = a_conn(1, address=peer_address("1.2.3.4", 8333), addr_name=peers[0])
    manager = a_manager([held], addnode_args=peers)
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 6
    )
    assert dialled == [(spec, RegTest().port) for spec in peers[1:]] * 2
    assert slept == [0.5, 0.5, 60] * 2


def test_the_added_loop_waits_two_seconds_with_nothing_to_dial(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1316: a round that tried nothing sleeps `2s`, not `60s`.

    `1.2.3.4:8333` is a literal IP, held by its own resolved `address`
    (btclib-org/btclib-node#1498) -- `addr_name` is set too, matching
    what a real dial through this same code would leave, but is not
    what the match is against here.
    """
    held = a_conn(1, address=peer_address("1.2.3.4", 8333), addr_name="1.2.3.4:8333")
    manager = a_manager([held], addnode_args=["1.2.3.4:8333"])
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 2
    )
    assert dialled == []
    assert slept == [2, 2]


def test_the_added_loop_with_no_addnode_still_loops_forever(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `-addnode` at all: the loop still sleeps 2s rather than returning.

    Core's own `ThreadOpenAddedConnections` never returns early on an
    empty `GetAddedNodeInfo`, since `AddNode` can grow the list at any
    later time; `add_added_peer` is this node's own equivalent
    (btclib-org/btclib-node#1350).
    """
    manager = a_manager()
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 2
    )
    assert dialled == []
    assert slept == [2, 2]


def test_the_added_loop_stops_where_no_addnode_grant_is_free(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1316: `MAX_ADDNODE_CONNECTIONS` added peers held take every grant.

    Every spec here is a literal IP, so each is held by its own held
    connection's resolved `address`, Core's own `mapConnected` arm
    (btclib-org/btclib-node#1498) -- `addr_name` is set too, matching
    what a real dial through this same code would leave, but is not
    what the match is against here.
    """
    peers = [f"10.0.0.{i}:8333" for i in range(1, 10)]
    conns = [
        a_conn(i, address=peer_address(f"10.0.0.{i + 1}", 8333), addr_name=spec)
        for i, spec in enumerate(peers[:8])
    ]
    manager = a_manager(conns, addnode_args=peers)
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 1
    )
    assert dialled == []
    assert slept == [2]


@pytest.mark.parametrize("option", ["connect", "addnode"])
def test_a_manual_dial_that_raises_is_logged_and_the_loop_goes_on(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    """ISS 1316: an exception out of one dial is logged, not the loop's end."""
    logged: list[str] = []
    peers = ["1.2.3.4:8333"]
    manager = (
        a_manager(connect=peers)
        if option == "connect"
        else a_manager(addnode_args=peers)
    )
    monkeypatch.setattr(manager.logger, "exception", logged.append)

    async def raises(host: str, port: int, *, use_v2transport: bool) -> NoReturn:
        raise RuntimeError(host)

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 3:
            raise _LoopStoppedError

    monkeypatch.setattr(manager, "async_connect_host", raises)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    loop = (
        manager._open_connect_peers
        if option == "connect"
        else manager._open_added_peers
    )
    with pytest.raises(_LoopStoppedError):
        asyncio.run(loop())
    assert len(logged) >= 2


def test_with_no_connect_peers_the_connect_loop_returns_at_once(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `-connect`: `_open_connect_peers` returns rather than sleeping.

    `_open_added_peers` has no such early return -- Core's own
    `ThreadOpenAddedConnections` loops forever regardless, since
    `add_added_peer` can fill an initially empty list at any later time
    (btclib-org/btclib-node#1350);
    `test_the_added_loop_with_no_addnode_still_loops_forever` is that
    loop's own empty-list case, run through `run_a_manual_loop` rather
    than let run free.
    """
    manager = a_manager()
    monkeypatch.setattr(manager, "async_connect_host", refuses_to_be_asked)
    asyncio.run(manager._open_connect_peers())


def test_open_connect_peers_resolves_a_hostname(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1264: a `-connect` peer given by name is resolved here too.

    Building the manager at all is already most of the test: `Config`
    and `P2pManager.__init__` keep each `-connect` spec as a string,
    unresolved, so building the manager resolves nothing and raises
    nothing.

    ISS 1493: the spec names a port, `8333`, distinct from regtest's own
    -- `addr_name` keeps it, `dest` verbatim rather than the bare host
    `test_open_connect_peers_keeps_a_portless_hostname_without_one`
    (below) proves for a spec naming none.
    """
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager(connect=["peer.example:8333"])
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )

    async def stop_after_one_sleep(seconds: float) -> NoReturn:
        raise _LoopStoppedError

    monkeypatch.setattr(asyncio, "sleep", stop_after_one_sleep)
    with pytest.raises(_LoopStoppedError):
        asyncio.run(manager._open_connect_peers())
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": False,
            "addr_name": "peer.example:8333",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_open_connect_peers_keeps_a_portless_hostname_without_one(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1493: a `-connect` spec naming no port has none on `addr_name`.

    The negative half of `test_open_connect_peers_resolves_a_hostname`:
    `dest` is `addr_name` verbatim either way, so a spec that never
    named a port does not gain the chain's own default one.
    """
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager(connect=["peer.example"])
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )

    async def stop_after_one_sleep(seconds: float) -> NoReturn:
        raise _LoopStoppedError

    monkeypatch.setattr(asyncio, "sleep", stop_after_one_sleep)
    with pytest.raises(_LoopStoppedError):
        asyncio.run(manager._open_connect_peers())
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": False,
            "addr_name": "peer.example",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_open_added_peers_resolves_a_hostname(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1301: an `-addnode` peer given by name names its connection too.

    `run_a_manual_loop` (above) proves `_open_added_peers`' own dial
    loop -- which `(host, port)` pairs it reaches and its retry timing
    -- by mocking `async_connect_host` itself, so none of its own tests
    exercise `async_connect_host`'s real body. This one does not mock
    it, the way `test_open_connect_peers_resolves_a_hostname` already
    does for `-connect`: `create_connection` is reached for real, so
    the `addr_name` it is given -- `node_str`, unresolved -- is proved
    to survive `_open_manual` in between, not only
    `async_connect_host`'s own.

    This spec names no port; `test_open_added_peers_keeps_a_port_when_given`
    (below) is ISS 1493's own positive, a spec that names one.
    """
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager(addnode_args=["peer.example"])
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )

    async def stop_after_one_sleep(seconds: float) -> NoReturn:
        raise _LoopStoppedError

    monkeypatch.setattr(asyncio, "sleep", stop_after_one_sleep)
    with pytest.raises(_LoopStoppedError):
        asyncio.run(manager._open_added_peers())
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": False,
            "addr_name": "peer.example",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_open_added_peers_keeps_a_port_when_given(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1493: an `-addnode` spec naming a port keeps it on `addr_name`.

    `addnode_args` keeps the raw spec (ISS 1224), and `addr_name`
    reflects it end to end, port included.
    """
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager(addnode_args=["peer.example:9999"])
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )

    async def stop_after_one_sleep(seconds: float) -> NoReturn:
        raise _LoopStoppedError

    monkeypatch.setattr(asyncio, "sleep", stop_after_one_sleep)
    with pytest.raises(_LoopStoppedError):
        asyncio.run(manager._open_added_peers())
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": False,
            "addr_name": "peer.example:9999",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_added_held_counts_a_literal_ip_by_its_resolved_address(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1498: `_added_held`'s own count uses the literal/name split too.

    `held`'s `addr_name` is deliberately a different port than its own
    `address`, so a match through `addr_name` alone would miss it --
    `_added_held` still counts it, through `_held_resolved_addresses`.
    """
    port = RegTest().port
    held = a_conn(
        1, address=peer_address("1.2.3.4", port), addr_name=f"1.2.3.4:{port + 1}"
    )
    manager = a_manager([held], addnode_args=["1.2.3.4"])
    assert manager._added_held() == 1


def test_the_added_loop_skips_a_literal_ip_held_by_a_different_route(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1498: a literal-IP `-addnode` is held by its resolved address.

    ISS 1493: `held` was dialled by name (a `-connect` or `onetry` spec
    naming a port), so its own `addr_name` is `"1.2.3.4:<port>"`, never
    equal to the bare `-addnode=1.2.3.4` spec's own raw string. Core's
    own `mapConnected` (`GetAddedNodeInfo`, `src/net.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag) keys on the resolved
    address instead, whatever route opened the connection, which is what
    this is held by here.
    """
    port = RegTest().port
    held = a_conn(1, address=peer_address("1.2.3.4", port), addr_name=f"1.2.3.4:{port}")
    manager = a_manager([held], addnode_args=["1.2.3.4"])
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 1
    )
    assert dialled == []
    assert slept == [2]


def test_the_added_loop_skips_a_literal_ip_with_its_own_port_held(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1498: a literal spec naming a port is held at that exact port.

    `held`'s own `addr_name` names a different host entirely, proving
    the match is against the resolved address and not a coincidence of
    `addr_name` text.
    """
    held = a_conn(
        1, address=peer_address("1.2.3.4", 9999), addr_name="unrelated.example"
    )
    manager = a_manager([held], addnode_args=["1.2.3.4:9999"])
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 1
    )
    assert dialled == []
    assert slept == [2]


def test_the_added_loop_dials_a_literal_ip_held_at_a_different_port(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1498: the same IP held at a different port is not a match.

    Core's own `mapConnected` keys on the whole resolved `CService`,
    address and port together, not the address alone.
    """
    held = a_conn(1, address=peer_address("1.2.3.4", 9999), addr_name="1.2.3.4:9999")
    manager = a_manager([held], addnode_args=["1.2.3.4:8888"])
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 1
    )
    assert dialled == [("1.2.3.4:8888", RegTest().port)]
    assert slept == [0.5]


def test_the_added_loop_dials_a_name_not_matched_by_resolved_address(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1498: a name spec is held by `addr_name` alone, never by address.

    `held`'s own resolved address coincides with where `peer.example`
    would dial, and its `addr_name` does not match the spec: Core's own
    `mapConnectedByName` arm never consults `mapConnected` for a name
    (`GetAddedNodeInfo`, `src/net.cpp`, at bitcoin/bitcoin@f0de87f040,
    the v32.1 tag), so this is dialled rather than skipped.
    """
    held = a_conn(
        1, address=peer_address("1.2.3.4", RegTest().port), addr_name="other.example"
    )
    manager = a_manager([held], addnode_args=["peer.example"])
    dialled, slept = run_a_manual_loop(
        manager._open_added_peers, manager, monkeypatch, 1
    )
    assert dialled == [("peer.example", RegTest().port)]
    assert slept == [0.5]


def test_async_connect_host_skips_a_resolved_address_already_held(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`AlreadyConnectedToAddressPort` keys on the resolved address alone.

    `async_connect_host`'s own inner resolved-address check keys on
    `endpoint_key`, `PeerDB`'s own address identity, regardless of
    `addr_name` -- unlike `_added_held`/`_open_added_peers`'s own
    literal/name split above (ISS 1498). ISS 2557: a host name is written
    `'...'`, as `masked_address` writes one.
    """
    logged, info = log_recorder()

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    held = a_conn(1, address=peer_address("5.6.7.8", 18444))
    manager = a_manager([held])
    monkeypatch.setattr(manager.logger, "info", info)
    asyncio.run(manager.async_connect_host("peer.example", 18444))
    assert logged == [
        "Not opening a connection to '...', already connected to 5.6.7.8:18444"
    ]


def test_async_connect_host_logs_when_no_candidate_comes_up(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1264: a manual dial that resolves but never connects is logged.

    `addr_fetch` defaults to `False`, so the log line runs -- unlike
    every `_process_addr_fetch` test, which always passes `addr_fetch=True`
    and so never reaches it (`ADDR_FETCH` giving up quietly, its own
    docstring). ISS 1493: `dest` names no port, so none is on the line
    either -- `default_port` is a fallback for the resolve alone, never
    printed on its own;
    `test_async_connect_host_logs_the_port_when_dest_names_one` (below)
    is the positive, a `dest` that names one.
    """
    logged, info = log_recorder()

    async def never_connects(address: NetworkAddressV2, scope_id: int = 0) -> None:
        return None

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["1.2.3.4"]))
    monkeypatch.setattr(manager_module, "dial", never_connects)
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "info", info)
    asyncio.run(manager.async_connect_host("1.2.3.4", 18444))
    assert logged == ["Dial to 1.2.3.4 did not come up"]


def test_async_connect_host_logs_the_port_when_dest_names_one(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1493: a `dest` naming its own port keeps it on the give-up line."""
    logged, info = log_recorder()

    async def never_connects(address: NetworkAddressV2, scope_id: int = 0) -> None:
        return None

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["1.2.3.4"]))
    monkeypatch.setattr(manager_module, "dial", never_connects)
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "info", info)
    asyncio.run(manager.async_connect_host("1.2.3.4:9999", 18444))
    assert logged == ["Dial to 1.2.3.4:9999 did not come up"]


@pytest.mark.parametrize(
    ("dest", "secret"),
    [
        (LEAK_WIF, LEAK_WIF),
        (LEAK_HEX, LEAK_HEX),
        *LEAK_ADDRESSES,
        (f"{LEAK_I2P_WIF}.b32.i2p:8333", LEAK_I2P_WIF),
        ("alice:short-pass@1.2.3.4:8333", "short-pass"),
    ],
)
def test_async_connect_host_writes_no_key_given_as_dest(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, dest: str, secret: str
) -> None:
    """ISS 2557: a key a resolver answers for is written `'...'`.

    A resolver that answers every name, as a wildcard search domain does,
    lets any text through, so `dest` is written as `masked_address` writes
    it on every line `async_connect_host` logs.
    """
    logged, info = log_recorder()

    async def never_connects(address: NetworkAddressV2, scope_id: int = 0) -> None:
        return None

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["1.2.3.4"]))
    monkeypatch.setattr(manager_module, "dial", never_connects)
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "info", info)
    asyncio.run(manager.async_connect_host(dest, 18444))
    assert logged == ["Dial to '...' did not come up"]
    assert_secret_free(ValueError(*logged), [secret])


def test_async_connect_host_writes_no_key_held_by_name(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 2557: the line of a `dest` held by name, logged before a lookup."""
    logged, info = log_recorder()
    held = a_conn(1, address=peer_address("1.2.3.4", 18444), addr_name=LEAK_WIF)
    manager = a_manager([held])
    monkeypatch.setattr(manager.logger, "info", info)
    asyncio.run(manager.async_connect_host(LEAK_WIF, 18444))
    assert logged == [
        "Not opening a connection to '...', already connected to it by name"
    ]
    assert_secret_free(ValueError(*logged), [LEAK_WIF])


def test_async_connect_host_writes_no_key_resolved_to_an_invalid_address(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 2557: Core's debug line writes `pszDest` whole (`src/net.cpp:421`).

    At bitcoin/bitcoin@f0de87f040, the v32.1 tag. The answer is a
    documentation-range one (RFC3849), which `is_valid` refuses.
    """
    logged, record = debug_recorder()
    monkeypatch.setattr(
        asyncio, "get_running_loop", lambda: _NamedLoop(["2001:db8::1"])
    )
    monkeypatch.setattr(manager_module, "dial", refuses_to_be_asked)
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    asyncio.run(manager.async_connect_host(LEAK_WIF, 18444))
    assert logged == [
        ("net", "Resolver returned invalid address [2001:db8::1]:18444 for '...'")
    ]
    assert_secret_free(ValueError(*(line for _, line in logged)), [LEAK_WIF])


def test_async_connect_host_caps_the_resolved_list_at_256_before_dialling(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1466: an answer past `Lookup`'s own 256th is never even seen.

    257 answers, the last one invalid (documentation-range, RFC3849 --
    not internal, so the cap alone is what has to drop it, `is_internal`
    having nothing to say about it), the first 256 valid: uncapped, the
    first pass above would walk as far as that 257th, invalid one and
    abort the whole attempt, dialling nothing, same as the
    invalid-candidate test above. `_MAX_RESOLVED_ADDRESSES` drops it
    before that pass ever runs, so the first pass sees only the 256
    valid answers, clears them, and the second pass dials the first
    (`src/net.cpp:413`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
    """
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    valid_answers = [f"10.0.0.{i}" for i in range(256)]
    monkeypatch.setattr(secrets, "SystemRandom", _NoShuffle)
    monkeypatch.setattr(
        asyncio,
        "get_running_loop",
        lambda: _NamedLoop([*valid_answers, "2001:db8::1"]),
    )
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager()
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    asyncio.run(manager.async_connect_host("seed.example", 18444))
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": False,
            "addr_name": "seed.example",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_async_connect_host_drops_an_internal_answer_before_counting_to_256(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1466: an internal answer never takes one of the 256 slots.

    `LookupIntern` drops an `IsInternal` answer at collection time and
    never counts it toward `nMaxSolutions` (`src/netbase.cpp:144-168`,
    at bitcoin/bitcoin@f0de87f040, the v32.1 tag). 257 raw answers: one
    internal, then 256 valid -- `dial` connects on the last of those 256
    alone, refusing every one ahead of it, so a dial only ever reaches
    it by trying every other valid candidate first and finding none of
    them connect, the real loop below and not a shortcut through it.

    Capping the raw list before filtering, rather than after, drops
    that last valid answer instead of the internal one -- it is the
    257th raw entry, one past a 256-wide cap taken before the internal
    one is removed from the count -- leaving 255 valid candidates, all
    of which `dial` refuses, so nothing connects. Filtering first
    leaves the internal one out of the count instead, and all 256 valid
    candidates, that last one included, get their turn.
    """
    ours, theirs = socket.socketpair()
    port = 18444
    valid_answers = [f"10.0.{i // 256}.{i % 256}" for i in range(256)]
    survivor = peer_address(valid_answers[-1], port)
    tried: list[NetworkAddressV2] = []

    async def connects(
        address: NetworkAddressV2, scope_id: int = 0
    ) -> socket.socket | None:
        tried.append(address)
        return ours if address == survivor else None

    monkeypatch.setattr(secrets, "SystemRandom", _NoShuffle)
    monkeypatch.setattr(
        asyncio,
        "get_running_loop",
        lambda: _NamedLoop(["fd6b:88c0:8724::1", *valid_answers]),
    )
    monkeypatch.setattr(manager_module, "dial", connects)
    made: list[dict[str, Any]] = []
    manager = a_manager()
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    asyncio.run(manager.async_connect_host("seed.example", port))
    assert tried == [peer_address(ip, port) for ip in valid_answers]
    assert made == [
        {
            "inbound": False,
            "automatic": False,
            "block_relay": False,
            "feeler": False,
            "use_v2transport": False,
            "addr_fetch": False,
            "addr_name": "seed.example",
            "scope_id": 0,
        }
    ]
    theirs.close()


def test_async_connect_host_dials_each_answer_at_its_scope(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 2292: an IPv6 answer is dialled at the scope it resolved to.

    `WrappedGetAddrInfo` keeps each answer's `sin6_scope_id`, and
    `ConnectDirectly` dials at it (`src/netbase.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag). One address at two scopes
    is two answers. An IPv4 answer has no scope. The connection made holds
    the scope it was dialled at, as `CNode::addr` does.
    """
    v6, v4 = socket.AF_INET6, socket.AF_INET
    answers = [
        (v4, ("1.2.3.4", 18444)),
        (v6, ("fe80::1", 18444, 0, 5)),
        (v6, ("fe80::1", 18444, 0, 6)),
    ]

    async def getaddrinfo(host: str, port: int, **kwargs: object) -> list[Any]:
        return [(family, None, None, None, sockaddr) for family, sockaddr in answers]

    ours, theirs = socket.socketpair()
    dialled: list[tuple[NetworkAddressV2, int]] = []

    async def connects_at_6(
        address: NetworkAddressV2, scope_id: int = 0
    ) -> socket.socket | None:
        dialled.append((address, scope_id))
        return ours if scope_id == 6 else None

    monkeypatch.setattr(secrets, "SystemRandom", _NoShuffle)
    monkeypatch.setattr(
        asyncio,
        "get_running_loop",
        lambda: SimpleNamespace(getaddrinfo=getaddrinfo),
    )
    monkeypatch.setattr(manager_module, "dial", connects_at_6)
    made: list[dict[str, Any]] = []
    manager = a_manager()
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    asyncio.run(manager.async_connect_host("peer.example", 18444))
    assert dialled == [
        (peer_address("1.2.3.4", 18444), 0),
        (peer_address("fe80::1", 18444), 5),
        (peer_address("fe80::1", 18444), 6),
    ]
    assert [kwargs["scope_id"] for kwargs in made] == [6]
    ours.close()
    theirs.close()


def test_connect_host_schedules_a_dial_on_this_manager_s_own_loop(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1264: `connect_host`, the `addnode` RPC's own `onetry`/`add` route.

    `run_coroutine_threadsafe(self.async_connect_host(host, port), ...)`,
    the one path a stubbed `p2p_manager` in `rpc/callbacks_test.py` never
    exercises for real.
    """
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager()
    try:
        wait_until_listening(target)
        dialer.start()
        wait_until(dialer.loop.is_running)
        dialer.connect_host("127.0.0.1", target_port)
        wait_until(lambda: dialer.pending_connections)
        wait_until(lambda: target.pending_connections)
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


def test_connect_typed_marks_the_dialled_connection_s_own_kind(
    a_manager: AManagerFactory,
) -> None:
    """`addconnection`'s own dial: `connect_host`'s sibling, naming a kind.

    Proven through a real dial rather than a stub, the same shape
    `test_connect_host_schedules_a_dial_on_this_manager_s_own_loop`
    above already argues for `connect_host` -- `create_connection`
    reads the four flags straight off what this call is given, here a
    block-relay-only connection's own combination.
    """
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager()
    try:
        wait_until_listening(target)
        dialer.start()
        wait_until(dialer.loop.is_running)
        dialer.connect_typed("127.0.0.1", target_port, automatic=True, block_relay=True)
        wait_until(lambda: dialer.pending_connections)
        (conn,) = dialer.pending_connections.values()
        assert conn.automatic is True
        assert conn.block_relay is True
        assert conn.feeler is False
        assert conn.addr_fetch is False
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


def test_connect_typed_releases_its_reservation_once_the_dial_concludes(
    a_manager: AManagerFactory,
) -> None:
    """`reserved` is released once the dial `connect_typed` schedules concludes.

    `add_connection` (`rpc/callbacks.py`) reserves ahead of
    `connect_typed`; the release is `_dial_and_release`'s `finally`, in
    a coroutine nothing here awaits, so `wait_until` reads the count.
    """
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager()
    try:
        wait_until_listening(target)
        dialer.start()
        wait_until(dialer.loop.is_running)
        assert dialer.reserve_automatic_slot("feeler") is not None
        assert dialer._reserved_outbound["feeler"] == 1
        dialer.connect_typed(
            "127.0.0.1", target_port, automatic=True, feeler=True, reserved="feeler"
        )
        wait_until(lambda: dialer.pending_connections)
        wait_until(lambda: dialer._reserved_outbound["feeler"] == 0)
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


def test_run_dials_a_connect_peer_without_an_explicit_dial(
    a_manager: AManagerFactory,
) -> None:
    """The `-connect` loop `run` starts reaches the peer -- issues #651, #1316.

    Nothing here ever calls `dialer.connect(...)`: `_open_connect_peers`
    is what has to reach `target` for this to pass.
    """
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager(connect=[f"127.0.0.1:{target_port}"])
    try:
        wait_until_listening(target)
        dialer.start()
        wait_until(lambda: dialer.pending_connections)
        wait_until(lambda: target.pending_connections)
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


def test_run_dials_an_added_peer_without_an_explicit_dial(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1316: the `-addnode` loop `run` starts reaches the peer."""
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager(addnode_args=[f"127.0.0.1:{target_port}"])
    try:
        wait_until_listening(target)
        dialer.start()
        wait_until(lambda: dialer.pending_connections)
        wait_until(lambda: target.pending_connections)
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


def test_run_dials_an_addr_fetch_peer_without_manage_connections(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1366: `run` starts `_open_addr_fetches`, not `manage_connections`.

    Queued before `start()`, since nothing else feeds `_addr_fetches`
    here -- no DNS seed, no `-seednode`.
    """
    target_port = get_random_port()
    target = a_running_manager(a_manager, target_port)
    dialer = a_manager()
    dialer._addr_fetches.append(("127.0.0.1", target_port))
    try:
        wait_until_listening(target)
        dialer.start()
        wait_until(lambda: dialer.pending_connections)
        wait_until(lambda: target.pending_connections)
    finally:
        dialer.stop()
        dialer.join(timeout=10)
        target.stop()
        target.join(timeout=10)


def test_a_peer_db_that_raises_does_not_stop_the_housekeeping(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `random_address` that raises logs and lets housekeeping go on."""
    logged: list[str] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=refuses_to_be_asked)
    manager = a_manager(peer_db=peer_db)
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    # still running when the pass ended: catching the exception and
    # returning would leave the node with no housekeeping at all
    assert asyncio.run(one_pass(manager)) is True
    assert logged


def automatic_conns(full_relay: int, block_relay: int) -> list[Any]:
    """Build that many full-relay and block-relay-only automatic peers."""
    return [a_conn(i, automatic=True) for i in range(full_relay)] + [
        a_conn(full_relay + i, automatic=True, block_relay=True)
        for i in range(block_relay)
    ]


@pytest.mark.parametrize("status", list(NodeStatus))
@pytest.mark.parametrize(
    ("full_relay", "block_relay", "dials"), [(7, 2, True), (8, 1, True), (8, 2, False)]
)
def test_eight_and_two_automatic_peers_are_the_target_however_far_the_sync_is(
    a_manager: AManagerFactory,
    status: NodeStatus,
    full_relay: int,
    block_relay: int,
    *,
    dials: bool,
) -> None:
    """ISS 1073, 1095: Core's two targets, eight and two, from the first pass.

    `m_max_outbound_full_relay` and `m_max_outbound_block_relay`: one
    short of either leaves room whatever `node.status` says, headers
    unsynced included, and both met fill it. The draw being asked for,
    or not, is the assertion.
    """
    drawn: list[None] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn.append(None))
    conns = automatic_conns(full_relay, block_relay)
    manager = a_manager(conns, peer_db=peer_db, status=status)
    asyncio.run(manager._maybe_dial_more_peers())
    assert bool(drawn) is dials


@pytest.mark.parametrize(
    ("full_relay", "block_relay", "kind"),
    [(0, 0, False), (7, 0, False), (7, 2, False), (8, 0, True), (8, 1, True)],
)
def test_block_relay_only_peers_are_dialled_once_full_relay_ones_are_met(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    full_relay: int,
    block_relay: int,
    *,
    kind: bool,
) -> None:
    """ISS 1095: `ThreadOpenConnections`' order, full-relay first.

    The dial is block-relay-only once eight full-relay peers are held,
    pending or not, and full-relay until then, whatever is held of the
    other kind. What `create_connection` is handed is the assertion.
    """
    ours, theirs = socket.socketpair()

    async def answers(address: NetworkAddressV2) -> socket.socket:
        return ours

    made: list[dict[str, Any]] = []
    monkeypatch.setattr(manager_module, "dial", answers)
    peer_db = a_peer_db_stub(
        is_empty=False, random_address=lambda: a_full_node("5.6.7.8", 18444)
    )
    conns = automatic_conns(full_relay, block_relay)
    manager = a_manager(peer_db=peer_db)
    for conn in conns:
        # distinct groups, so that the draw is refused for nothing else
        conn.address = peer_address(f"10.{conn.id}.0.1", 18444)
        manager.pending_connections[conn.id] = conn
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    with ours, theirs:
        asyncio.run(manager._maybe_dial_more_peers())
    assert made == [
        {
            "inbound": False,
            "automatic": True,
            "block_relay": kind,
            "feeler": False,
            "use_v2transport": False,
        }
    ]


@pytest.mark.parametrize(
    ("started", "due", "dials"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_an_extra_block_relay_only_peer_waits_for_the_start_and_the_timer(
    a_manager: AManagerFactory, *, started: bool, due: bool, dials: bool
) -> None:
    """ISS 1095: past both targets, one more once the timer comes due.

    Core's `m_start_extra_block_relay_peers` and `next_extra_block_relay`
    both have to allow it, and picking it draws the timer again, so a
    second pass straight after dials nothing.
    """
    drawn: list[None] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn.append(None))
    manager = a_manager(automatic_conns(8, 2), peer_db=peer_db)
    manager.start_extra_block_relay_peers = started
    manager._next_extra_block_relay = time.time() + (-1 if due else 60)
    asyncio.run(manager._maybe_dial_more_peers())
    assert bool(drawn) is dials
    drawn.clear()
    asyncio.run(manager._maybe_dial_more_peers())
    assert not drawn


def test_the_extra_block_relay_only_timer_is_drawn_as_the_manager_runs(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run` draws Core's `next_extra_block_relay` off its own start."""
    monkeypatch.setattr(manager_module, "_exponential_delay", lambda mean: mean)
    manager = a_manager(listen=False, max_connections=0)
    assert manager._next_extra_block_relay == math.inf
    before = time.time()
    manager.start()
    wait_until(manager.loop.is_running)
    assert before + 300 <= manager._next_extra_block_relay <= time.time() + 300


@pytest.mark.parametrize(
    ("max_connections", "full_relay", "block_relay", "dials"),
    [(8, 7, 0, True), (8, 8, 0, False), (9, 8, 0, True), (9, 8, 1, False)],
)
def test_the_outbound_grants_are_core_s_semaphore(
    a_manager: AManagerFactory,
    max_connections: int,
    full_relay: int,
    block_relay: int,
    *,
    dials: bool,
) -> None:
    """ISS 1095: `semOutbound`, `min(automatic outbound, -maxconnections)`.

    At `-maxconnections=8` the eight full-relay peers take every grant
    and no block-relay-only peer is dialled; at nine one is, and then
    nothing more, not even the extra one.
    """
    drawn: list[None] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn.append(None))
    manager = a_manager(
        automatic_conns(full_relay, block_relay),
        peer_db=peer_db,
        max_connections=max_connections,
    )
    manager.start_extra_block_relay_peers = True
    manager._next_extra_block_relay = 0
    asyncio.run(manager._maybe_dial_more_peers())
    assert bool(drawn) is dials


def test_an_exponential_delay_has_the_mean_it_is_given() -> None:
    """Core's `rand_exp_duration`: positive draws, averaging the mean."""
    draws = [manager_module._exponential_delay(300) for _ in range(20_000)]
    assert min(draws) > 0
    assert 280 < sum(draws) / len(draws) < 320


def test_no_automatic_outbound_slot_means_no_dial(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`max_connections=0`: no dial, however much room the target leaves.

    The peer db refuses to be asked, as in the test above, so a quiet
    log is the assertion; the same manager at the default limit is the
    control that the refusal is reached at all.
    """
    for max_connections, dials in ((0, False), (DEFAULT_MAX_PEER_CONNECTIONS, True)):
        peer_db = a_peer_db_stub(is_empty=False, random_address=refuses_to_be_asked)
        manager = a_manager(peer_db=peer_db, max_connections=max_connections)
        logged: list[str] = []
        monkeypatch.setattr(manager.logger, "exception", logged.append)
        asyncio.run(one_pass(manager))
        assert bool(logged) is dials


@pytest.mark.parametrize(
    "conns",
    [
        pytest.param(
            [a_conn(i, inbound=True) for i in range(8)],
            id="eight-inbound",
        ),
        pytest.param(
            [a_conn(i) for i in range(8)],
            id="eight-addnode",
        ),
        pytest.param(
            [a_conn(1, status=P2pConnStatus.Open, inbound=True)],
            id="one-inbound-pending",
        ),
    ],
)
def test_a_connection_not_dialled_automatically_leaves_the_target_open(
    a_manager: AManagerFactory, conns: Sequence[Any]
) -> None:
    """ISS 1065: inbound and `-connect`/`-addnode` peers do not fill the target.

    Eight of either are the target: counted, they would stop the draw,
    so the draw being asked for is the assertion. An `a_conn` that is
    neither inbound nor `automatic` is what `async_connect`, the
    `-connect`/`-addnode` route, builds.
    """
    drawn: list[None] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn.append(None))
    manager = a_manager(peer_db=peer_db)
    for conn in conns:
        manager.pending_connections[conn.id] = conn
    asyncio.run(manager._maybe_dial_more_peers())
    assert drawn


def test_eight_and_two_automatic_peers_fill_the_target(
    a_manager: AManagerFactory,
) -> None:
    """The control for the test above: ten dialled automatically fill it."""
    drawn: list[None] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn.append(None))
    conns = automatic_conns(8, 2)
    manager = a_manager(conns, peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert not drawn


def test_a_connection_removed_between_the_check_and_the_send_is_not_a_keyerror(
    a_manager: AManagerFactory,
) -> None:
    """#359: `send` on a connection popped mid-lookup does not raise `KeyError`.

    `send` reads `.get()`, one dict lookup, rather than an `in` check
    followed by a subscript -- a connection popped between the two
    (`remove_connection`, on this manager's own loop, on every pass of
    `manage_connections`) would reach the caller as a `KeyError` out of
    the subscript.
    """

    class PoppingOnContains(dict[int, Any]):
        @override
        def __contains__(self, key: object) -> bool:
            found = dict.__contains__(self, key)
            if found:
                # simulates `remove_connection` popping the instant `in`
                # answers True, before a subscript that would follow it
                dict.pop(self, cast("int", key), None)
            return found

    conn = a_conn(1)
    manager = a_manager()
    manager.connections = PoppingOnContains({1: conn})

    # Both of `__contains__`'s own branches, the two answers an
    # `in`-then-subscript shape would get: found once, popping as a side
    # effect, then not found.
    assert 1 in manager.connections
    assert 1 not in manager.connections

    manager.connections[1] = conn
    manager.send(cast("Payload", "message"), 1)
    assert conn.sent == ["message"]


def test_a_message_for_a_connection_that_is_gone_is_dropped(
    a_manager: AManagerFactory,
) -> None:
    """`send` to an unknown id is dropped; a real one still gets the message."""
    conn = a_conn(1)
    manager = a_manager([conn])
    manager.send(cast("Payload", "message"), 99)
    assert conn.sent == []
    manager.send(cast("Payload", "message"), 1)
    assert conn.sent == ["message"]


def test_every_connection_is_pinged_and_every_connection_is_stopped(
    a_manager: AManagerFactory,
) -> None:
    """`ping_all` skips a pending peer, `stop_all` closes it anyway.

    `ping` is post-handshake like `inv`/`tx`, so a connection still
    mid-handshake is not one `ping_all` reaches (btclib-org/btclib-node#131);
    shutdown is different, and `stop_all` closes it regardless.
    """
    first, second = a_conn(1), a_conn(2)
    pending = a_conn(3, status=P2pConnStatus.Open)
    manager = a_manager([first, second])
    manager.pending_connections[pending.id] = pending
    manager.ping_all()
    assert first.sent == ["ping"]
    assert second.sent == ["ping"]
    # `ping` is as much a post-handshake message as `inv`/`tx` is, so a
    # connection still finishing its handshake is not one of "every
    # connection" ping_all reaches: btclib-org/btclib-node#131
    assert pending.sent == []
    manager.stop_all()
    assert first.stopped == [True]
    assert second.stopped == [True]
    # shutdown is different: a socket mid-handshake still gets closed
    assert pending.stopped == [True]


def test_a_transaction_of_our_own_is_handed_to_the_download_manager(
    a_manager: AManagerFactory,
) -> None:
    """`broadcast_raw_transaction` queues into `download_manager`, nothing else.

    The RPC's `sendrawtransaction`, which is the other way a transaction leaves
    this node: `DownloadManager.tx_download` is what turns this into an `inv` --
    on its own per-peer schedule, gated on `relay_tx` and unreachable from a
    connection still mid-handshake exactly as a relayed transaction's own entry
    in the same list is -- rather than this method pushing a `Tx` of its own the
    instant it is called, which is the distinguisher #141 is about.
    """
    manager = a_manager()
    tx = generate_random_transaction()
    manager.broadcast_raw_transaction(tx, 1000)
    assert manager.node.download_manager.received_txs == [(None, tx.hash)]


def test_an_empty_peer_db_is_not_asked_for_an_address(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`is_empty` skips the draw entirely, rather than drawing from nothing.

    Nothing to draw from: asking anyway is how a node with no peers
    spends its housekeeping raising and logging.
    """
    manager = a_manager()
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    asyncio.run(one_pass(manager))
    assert not logged


def test_a_peer_db_with_nothing_dialable_is_a_pass_that_does_nothing(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `random_address` of `None` with `is_empty` false is a quiet no-op pass.

    `is_empty` is false and the draw still comes back with nothing: a table of
    onion and CJDNS addresses answers this way. The pass has to do nothing and
    come round again -- dialling the nothing it was handed would raise into the
    loop's own handler once every tenth of a second.
    """
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: None)
    manager = a_manager(peer_db=peer_db)
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    assert asyncio.run(one_pass(manager)) is True
    assert not logged
    assert not manager.connections


def test_a_peer_that_answers_the_dial_becomes_a_connection(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful dial lands a pending outbound connection with its socket."""
    ours, theirs = socket.socketpair()

    async def answers(address: NetworkAddressV2) -> socket.socket:
        return ours

    monkeypatch.setattr(manager_module, "dial", answers)
    peer_db = a_peer_db_stub(
        is_empty=False,
        random_address=lambda: a_full_node("5.6.7.8", 18444),
    )
    manager = a_manager(peer_db=peer_db)

    async def dial() -> None:
        await one_pass(manager)
        # dialled, not yet handshaken: `create_connection` is what
        # `one_pass` reaches, and it starts every connection pending
        (conn,) = manager.pending_connections.values()
        assert conn.client is ours
        assert not conn.inbound
        assert conn.automatic
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)

    with ours, theirs:
        # on the manager's own loop, which is the one it schedules the
        # connection's loop on. asyncio.run would build a second one and
        # leave the manager holding a loop the fixture then never closes
        manager.loop.run_until_complete(dial())


@pytest.mark.parametrize("block_relay", [True, False])
def test_create_connection_marks_a_block_relay_only_connection(
    a_manager: AManagerFactory, *, block_relay: bool
) -> None:
    """ISS 1095: the kind is on the connection before its task first runs.

    `own_version` reads it for the relay flag, so it is set before the
    task is scheduled.
    """
    manager = a_manager()
    ours, theirs = socket.socketpair()
    address = peer_address("1.2.3.4", 18444)

    async def create() -> None:
        manager.create_connection(
            ours, address, inbound=False, automatic=True, block_relay=block_relay
        )
        (conn,) = manager.pending_connections.values()
        assert conn.block_relay is block_relay
        assert conn.automatic
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)

    with ours, theirs:
        manager.loop.run_until_complete(create())


@pytest.mark.parametrize(("inbound", "verb"), [(True, "Accepted"), (False, "Dialled")])
def test_create_connection_logs_the_id_beside_the_address(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    inbound: bool,
    verb: str,
) -> None:
    """#611: the id a connection is given is logged beside its address.

    The earliest point every path into a connection shares, dialled or
    accepted, before any wire message is parsed -- proved directly here
    rather than only through `callbacks.verack`'s own line, which a
    handshake failure can leave unreached.
    """
    logged, info = log_recorder()
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "info", info)
    ours, theirs = socket.socketpair()
    address = peer_address("1.2.3.4", 18444)

    async def create() -> None:
        manager.create_connection(ours, address, inbound=inbound)
        (conn,) = manager.pending_connections.values()
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)

    with ours, theirs:
        manager.loop.run_until_complete(create())

    assert logged == [f"{verb} 1.2.3.4:18444, connection 0"]


def test_create_connection_keeps_the_bind_address_past_the_socket(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2168: `addr_bind` is read once, so it outlives the socket.

    Core's `CNode::addrBind` is set when the node is built, from
    `GetBindAddress` (`src/netbase.cpp`, at bitcoin/bitcoin@f0de87f040,
    the v32.1 tag), and `getpeerinfo` answers it after
    `CloseSocketDisconnect` has reset the socket.
    """
    manager = a_manager()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        ours = socket.create_connection(("127.0.0.1", port), timeout=20)
        theirs, _ = listener.accept()
    bound = ours.getsockname()[1]
    address = peer_address("127.0.0.1", port)

    async def create() -> Connection:
        manager.create_connection(ours, address, inbound=False)
        (conn,) = manager.pending_connections.values()
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)
        return conn

    with ours, theirs:
        conn = manager.loop.run_until_complete(create())
    # a closed descriptor, or on Windows no socket at all
    with pytest.raises(OSError, match=rf"\[(Errno {errno.EBADF}|WinError 10038)\]"):
        ours.getsockname()
    assert conn.addr_bind == f"127.0.0.1:{bound}"


@pytest.mark.parametrize("handshaken", [True, False], ids=["handshaken", "pending"])
def test_a_peer_this_node_drops_leaves_the_tables_before_its_socket_closes(
    a_manager: AManagerFactory, *, handshaken: bool
) -> None:
    """ISS 2416: once the peer sees the hangup, `getpeerinfo` has no entry.

    Core's `DisconnectNodes` takes a node out of `m_nodes`, which
    `GetNodeStats` and `GetNodeCount` read, before `CloseSocketDisconnect`
    (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag). No
    `_prune_stale_connections` pass runs here, so only `Connection._close`
    can have dropped it.
    """
    manager = a_manager()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        ours = socket.create_connection(("127.0.0.1", port), timeout=20)
        theirs, _ = listener.accept()

    async def drop() -> Connection:
        manager.create_connection(ours, peer_address("127.0.0.1", port), inbound=True)
        (conn,) = manager.pending_connections.values()
        if handshaken:
            manager.promote_connection(conn.id)
        # what `DownloadManager.block_download` does to a staller
        conn.stop()
        # the peer's end reads the close
        assert await manager.loop.sock_recv(theirs, 1) == b""
        return conn

    with ours, theirs:
        # non-blocking, as `sock_recv` needs it
        theirs.settimeout(0)
        conn = manager.loop.run_until_complete(drop())
    assert conn.status == P2pConnStatus.Closed
    assert conn.id not in manager.connections
    assert conn.id not in manager.pending_connections


def test_a_connection_stopped_at_shutdown_is_finalized_once(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2416: `stop` empties the tables before it stops each connection.

    Core's `StopNodes` swaps `m_nodes` out before it closes each node
    (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag), so no
    `DisconnectNodes` drops one again. Here `Connection._close` then finds
    nothing to drop, and a full outbound peer is told to the table once.
    """
    peer_db = a_peer_db_stub(is_empty=True)
    manager = a_manager(peer_db=peer_db, listen=False, max_connections=0)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        ours = socket.create_connection(("127.0.0.1", port), timeout=20)
        theirs, _ = listener.accept()
    address = peer_address("127.0.0.1", port)

    async def connect() -> None:
        manager.create_connection(ours, address, inbound=False)
        (conn,) = manager.pending_connections.values()
        manager.promote_connection(conn.id)

    with ours, theirs:
        manager.loop.run_until_complete(connect())
        manager.stop()
        # `_close` ran: a closed socket's own fileno is -1
        assert ours.fileno() == -1
    assert peer_db.connected_to == [address]


def test_a_dropped_peer_sees_the_close_where_the_table_refuses_the_write(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2416: a raise from `remove_connection` still closes the socket.

    `_finalize` writes to the address table, a store that can fail. The
    error reaches the loop's exception handler, and the peer reads the
    close all the same.
    """

    def refuses(_: NetworkAddressV2) -> None:
        raise OSError(errno.ENOSPC, "no space left")

    peer_db = a_peer_db_stub(is_empty=True, connected=refuses)
    manager = a_manager(peer_db=peer_db, listen=False, max_connections=0)
    reported: list[object] = []
    manager.loop.set_exception_handler(
        lambda _, context: reported.append(context.get("exception"))
    )
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        ours = socket.create_connection(("127.0.0.1", port), timeout=20)
        theirs, _ = listener.accept()

    async def drop() -> None:
        manager.create_connection(ours, peer_address("127.0.0.1", port), inbound=False)
        (conn,) = manager.pending_connections.values()
        manager.promote_connection(conn.id)
        conn.stop()
        # the peer's end reads the close, where a socket left open would
        # time out
        read = manager.loop.sock_recv(theirs, 1)
        assert await asyncio.wait_for(read, 10) == b""

    with ours, theirs:
        # non-blocking, as `sock_recv` needs it
        theirs.settimeout(0)
        manager.loop.run_until_complete(drop())
        # a closed socket's own fileno is -1
        assert ours.fileno() == -1
    assert [type(error) for error in reported] == [OSError]
    assert not manager.connections


@pytest.mark.parametrize(
    ("family", "host", "answer"),
    [
        (socket.AF_INET, "127.0.0.1", "127.0.0.1:8333"),
        (socket.AF_INET6, "fe80::1", "[fe80::1]:8333"),
        (socket.AF_INET6, "2a01:4f8::3", "[2a01:4f8::3]:8333"),
        (socket.AF_INET6, "::ffff:127.0.0.1", "127.0.0.1:8333"),
        (socket.AF_INET, "0.0.0.0", None),  # noqa: S104
        (socket.AF_INET, "255.255.255.255", None),
        (socket.AF_INET6, "::", None),
        (socket.AF_INET6, "::ffff:0.0.0.0", None),
        (socket.AF_INET6, "2001:db8::1", None),
        (socket.AF_INET6, "3fff::1", None),
        (socket.AF_INET6, "fd6b:88c0:8724::1", None),
    ],
)
def test_bind_address_is_none_where_is_valid_refuses_it(
    a_manager: AManagerFactory,
    family: socket.AddressFamily,
    host: str,
    answer: str | None,
) -> None:
    """Core's `getpeerinfo` writes `addrbind` only where `IsValid` holds.

    `addrBind.IsValid()` (`src/rpc/net.cpp`, at bitcoin/bitcoin@f0de87f040,
    the v32.1 tag) refuses, among others, the unspecified and broadcast
    addresses, the documentation ranges and the internal prefix
    (`CNetAddr::IsValid`, `src/netaddress.cpp`, same sha). A mapped v4
    address is read as v4.
    """
    bound = SimpleNamespace(family=family, getsockname=lambda: (host, 8333))
    assert a_manager()._bind_address(cast("socket.socket", bound)) == answer


def test_bind_address_is_none_where_core_holds_it_invalid(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GetBindAddress` answers no address for a failed `getsockname`, logged.

    Nor for a family other than IPv4 or IPv6, which `CService::SetSockAddr`
    refuses (`src/netaddress.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag): a stand-in, since `socketpair` falls back to `AF_INET` where the
    platform has none.
    """
    logged, warning = log_recorder()
    manager = a_manager()
    monkeypatch.setattr(manager.logger, "warning", warning)
    closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed.close()
    assert manager._bind_address(closed) is None
    assert logged == ["getsockname failed"]
    other = SimpleNamespace(family=socket.AF_UNSPEC, getsockname=lambda: "")
    assert manager._bind_address(cast("socket.socket", other)) is None
    assert logged == ["getsockname failed"]


def test_a_connections_id_still_resolves_to_its_address_when_the_handshake_fails_before_verack(
    a_manager: AManagerFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#611: a malformed `version` raises strictly before `verack` ever runs.

    `callbacks.verack`'s own id-address pairing (#526) never reaches a
    connection dropped this way. Reading `create_connection`'s own line
    back beside `handle_p2p_handshake`'s own exception line (also #526)
    is what still resolves the id either of them names to the address
    the first one names -- proved end to end, against the real
    `version` callback raising on the malformed bytes the issue itself
    reproduces with, rather than against a stand-in that raises on cue.
    """
    log_path = tmp_path / "debug.log"
    logger = Logger(log_path, debug=True)
    manager = a_manager()
    monkeypatch.setattr(manager, "logger", logger)
    monkeypatch.setattr(manager.node, "logger", logger)
    monkeypatch.setattr(manager.node, "p2p_manager", manager, raising=False)
    monkeypatch.setattr(manager.node, "tx_checks", TxChecks(), raising=False)
    monkeypatch.setattr(manager.node, "pending_getdata", {}, raising=False)
    monkeypatch.setattr(manager.node, "pending_cfilters", {}, raising=False)
    monkeypatch.setattr(
        manager.node,
        "download_manager",
        SimpleNamespace(
            orphanage=SimpleNamespace(have_tx_to_reconsider=lambda peer: False)
        ),
        raising=False,
    )
    ours, theirs = socket.socketpair()
    address = peer_address("1.2.3.4", 18444)

    async def create() -> Any:
        manager.create_connection(ours, address, inbound=True)
        (conn,) = manager.pending_connections.values()
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)
        return conn

    with ours, theirs:
        conn = manager.loop.run_until_complete(create())
        manager.handshake_messages.append(("version", b"garbage", conn.id, 7, 0.0))
        handle_p2p_handshake(manager.node)
    logger.close()

    lines = log_path.read_text(encoding="utf-8").splitlines()
    (created,) = [line for line in lines if "Accepted 1.2.3.4:18444" in line]
    (failed,) = [line for line in lines if "Handling version from connection" in line]
    assert f"connection {conn.id}" in created
    assert f"connection {conn.id} failed" in failed
    # the fact #526's own comment argues: the failing line never repeats
    # the address, so `created` above is what makes `conn.id` resolvable
    # at all
    assert "1.2.3.4" not in failed


def a_running_manager(a_manager: AManagerFactory, port: int) -> P2pManager:
    """Build and start a `P2pManager` without waiting for it to listen."""
    manager = a_manager(port=port)
    manager.start()
    return manager


def test_a_manager_says_when_it_is_listening_and_not_before(
    a_manager: AManagerFactory,
) -> None:
    """#46: `is_alive()` holds before `run` has bound anything.

    A peer dialled on the strength of it is refused, silently and once,
    and the test that dialled then waits out its whole timeout. What
    this pins is the answer to that: an event the manager sets when the
    socket is bound, after which an accept cannot be missed.
    """
    port = get_random_port()
    manager = a_manager(port=port)
    # what the event answers is the bind and not the thread: a manager
    # that has not been started is not listening, and neither is one
    # whose `run` has not yet reached the coroutine that binds
    assert not manager.listening.is_set()
    manager.start()
    try:
        wait_until_listening(manager)
        with socket.create_connection(("127.0.0.1", port), timeout=20) as peer:
            # a raw socket, not a peer that speaks the protocol: nothing
            # answers this node's `version`, so the handshake never
            # reaches `verack` and the accepted connection stays pending
            wait_until(lambda: manager.pending_connections)
            (conn,) = manager.pending_connections.values()
            assert conn.inbound
            assert conn.address.port == peer.getsockname()[1]
            # and nothing is sent to an inbound peer ahead of its own
            # `version`, as Core sends none (ISS 1207)
            peer.settimeout(0.5)
            with pytest.raises(TimeoutError):
                peer.recv(4096)
    finally:
        manager.stop()
        manager.join(timeout=10)
    assert not manager.is_alive()


def test_a_manager_accepts_an_ipv6_peer_too(  # pragma: no cover -- the body needs IPv6
    a_manager: AManagerFactory,
) -> None:
    """A manager also binds IPv6, accepting a peer that dials it over `::1`."""
    port = get_random_port()
    manager = a_running_manager(a_manager, port)
    wait_until_listening(manager)
    try:
        peer = socket.create_connection(("::1", port), timeout=20)
    except OSError as refused:
        manager.stop()
        manager.join(timeout=10)
        pytest.skip(f"this host has no IPv6: {refused}")
    # held open across the stop rather than closed by a `with`, on
    # `test_stopping_a_running_manager_stops_the_connections_it_holds`'s
    # own reasoning: closing it here races the still-running
    # `Connection`'s own read against the `stop` below
    with closing(peer):
        wait_until(lambda: manager.pending_connections)
        (conn,) = manager.pending_connections.values()
        assert conn.address.network_id == BIP155Network.IPV6
        assert conn.address.port == peer.getsockname()[1]
        manager.stop()
        manager.join(timeout=10)


@pytest.mark.parametrize(
    (
        "max_connections",
        "max_inbound",
        "max_outbound_full_relay",
        "max_outbound_block_relay",
        "grant",
    ),
    [
        # Core's own default: eleven outbound slots reserved, the rest
        # inbound, eight of the eleven full-relay and two block-relay-only
        (DEFAULT_MAX_PEER_CONNECTIONS, 189, 8, 2, 11),
        # one past the reservation: a single inbound slot
        (12, 1, 8, 2, 11),
        # one block-relay-only slot left over by the full-relay eight
        (9, 0, 8, 1, 9),
        # under the reservation: no inbound slot, and the full-relay
        # target and the grant are the total itself
        (5, 0, 5, 0, 5),
        (0, 0, 0, 0, 0),
    ],
)
def test_max_connections_is_divided_the_way_core_divides_it(
    a_manager: AManagerFactory,
    *,
    max_connections: int,
    max_inbound: int,
    max_outbound_full_relay: int,
    max_outbound_block_relay: int,
    grant: int,
) -> None:
    """`CConnman::Init`'s division, and the size of `semOutbound`."""
    manager = a_manager(max_connections=max_connections)
    assert manager.max_inbound == max_inbound
    assert manager.max_outbound_full_relay == max_outbound_full_relay
    assert manager.max_outbound_block_relay == max_outbound_block_relay
    assert manager.max_automatic_outbound == grant


def test_an_inbound_peer_past_the_limit_is_refused_until_a_slot_frees(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1054: the (N+1)th inbound peer is closed; a closed one frees a slot.

    `max_connections=12` leaves one inbound slot, eleven being reserved
    for outbound. Raw sockets rather than peers that speak the protocol:
    the first stays pending, holding its slot the same as a peer past
    `verack` would. That one peer is protected from eviction (ISS 1064),
    its netgroup being among the four kept, so the second is refused,
    and closed before `create_connection` runs for it, which
    `last_connection_id` not moving says.
    """
    port = get_random_port()
    manager = a_manager(port=port, max_connections=12)
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.start()
    wait_until_listening(manager)
    with closing(socket.create_connection(("127.0.0.1", port), timeout=20)):
        wait_until(lambda: manager.pending_connections)
        assert manager.last_connection_id == 0
        with closing(
            socket.create_connection(("127.0.0.1", port), timeout=20)
        ) as second:
            # an orderly close, with nothing sent first: this node's own
            # `version` is what an accepted peer reads, and a peer that
            # sent nothing and was read nothing is closed with a FIN
            second.settimeout(20)
            assert second.recv(4096) == b""
        assert manager.last_connection_id == 0
        assert len(manager.pending_connections) == 1
        assert (
            "net",
            "failed to find an eviction candidate - connection dropped (full)",
        ) in logged
    # the first peer closed by the `with`: its `Connection` reads the close,
    # `manage_connections` lets go of it, and the slot is free again
    wait_until(lambda: not manager.pending_connections)
    with closing(socket.create_connection(("127.0.0.1", port), timeout=20)) as third:
        wait_until(lambda: manager.pending_connections)
        (conn,) = manager.pending_connections.values()
        assert conn.id == 1
        assert conn.address.port == third.getsockname()[1]
        manager.stop()
        manager.join(timeout=10)


def test_a_full_manager_evicts_an_inbound_peer_to_accept_a_new_one(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1064: past the inbound share, a held peer makes way for a new one.

    `max_connections=32` leaves twenty-one inbound slots. Twenty-one raw
    sockets from one address answer no ping and relay nothing, so Core's
    fixed protections keep twenty of them -- four by netgroup, eight by
    ping, four by transaction, four by block -- and the ratio keeps none
    of one: one is left to evict, and the twenty-second peer takes its
    slot.
    """
    port = get_random_port()
    manager = a_manager(port=port, max_connections=32)
    assert manager.max_inbound == 21
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        for _ in range(manager.max_inbound):
            peers.enter_context(
                closing(socket.create_connection(("127.0.0.1", port), timeout=20))
            )
        wait_until(lambda: len(manager.pending_connections) == manager.max_inbound)
        held = set(manager.pending_connections)
        peers.enter_context(
            closing(socket.create_connection(("127.0.0.1", port), timeout=20))
        )
        wait_until(lambda: manager.last_connection_id == manager.max_inbound)
        wait_until(lambda: len(manager.pending_connections) == manager.max_inbound)
        (evicted,) = held - set(manager.pending_connections)
        assert manager.max_inbound in manager.pending_connections
        assert any(
            line.startswith(
                f"selected inbound connection for eviction, disconnecting peer={evicted}"
                " peeraddr=127.0.0.1:"
            )
            for category, line in logged
            if category == "net"
        )
        manager.stop()
        manager.join(timeout=10)


def public_listener(manager: P2pManager) -> socket.socket:
    """Return the listener bound on every IPv4 interface, not the onion one."""
    return next(
        s
        for s in manager._server_sockets
        if s.getsockname()[0] == "0.0.0.0"  # noqa: S104
    )


def land_an_inbound_peer(
    manager: P2pManager,
    host: str,
    port: int,
    *,
    local: str = "127.0.0.1",
    scope: int | None = None,
) -> tuple[socket.socket, socket.socket]:
    """Hand `server` an accepted socket that says it came from `host`.

    Through `P2pManager._accept_queues`, since a peer the suite can
    really connect from is a local one, which is never discouraged.
    The socket is one end of a loopback connection on `local`, as
    `server` reads the address it is bound to. Returns the pair, the second
    being the peer's own end. A `scope` makes the address an `AF_INET6`
    one's four elements.
    """
    server_socket = public_listener(manager)
    wait_until(lambda: server_socket in manager._accept_queues)
    family = socket.AF_INET6 if ":" in local else socket.AF_INET
    with socket.create_server((local, 0), family=family) as pair_listener:
        theirs = socket.create_connection(pair_listener.getsockname()[:2])
        ours, _ = pair_listener.accept()
    sockaddr = (host, port) if scope is None else (host, port, 0, scope)
    manager.loop.call_soon_threadsafe(
        manager._accept_queues[server_socket].put_nowait, (ours, sockaddr)
    )
    theirs.settimeout(20)
    return ours, theirs


def test_an_inbound_connection_s_cache_key_is_its_accepted_local_socket(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1478, ISS 1722: `create_connection` keys a peer by its local socket.

    `server` reads the local half off the accepted socket, as Core's
    `CreateNodeFromAcceptedSocket` does with `GetBindAddress`: its host
    and port, not those of the `0.0.0.0` listener it came through.
    """
    manager = a_manager(port=get_random_port())
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        accepted = []
        for number, host in enumerate(["1.2.3.4", "1.2.3.5"]):
            ours, theirs = land_an_inbound_peer(manager, host, 50000 + number)
            peers.enter_context(closing(theirs))
            accepted.append(ours)
        wait_until(lambda: len(manager.pending_connections) == 2)
        for number, ours in enumerate(accepted):
            local_host, local_port = ours.getsockname()[:2]
            assert manager.pending_connections[number].addr_cache_key == (
                BIP155Network.IPV4,
                local_host,
                local_port,
            )
        assert accepted[0].getsockname() != public_listener(manager).getsockname()
        manager.stop()
        manager.join(timeout=10)


def test_a_wildcard_listener_keys_each_local_address_apart(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1722: two local addresses on one wildcard bind get two caches.

    Core hashes the accepted socket's own address into `m_network_key`,
    so that a node cannot be linked across its addresses by its `getaddr`
    answers. The accepted sockets below are on `127.0.0.1` and `::1`.
    """
    manager = a_manager(port=get_random_port())
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, first = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(first))
        try:
            _, second = land_an_inbound_peer(manager, "1.2.3.4", 50001, local="::1")
        except OSError as refused:  # pragma: no cover -- runs only without IPv6
            manager.stop()
            manager.join(timeout=10)
            pytest.skip(f"this host has no IPv6: {refused}")
        peers.enter_context(closing(second))
        wait_until(lambda: len(manager.pending_connections) == 2)
        keys = {conn.addr_cache_key for conn in manager.pending_connections.values()}
        assert {key[1] for key in keys if key} == {"127.0.0.1", "::1"}
        assert len(keys) == 2
        manager.stop()
        manager.join(timeout=10)


@pytest.mark.parametrize("onion", [True, False])
def test_a_connection_is_tagged_by_the_listener_it_reached(
    a_manager: AManagerFactory, *, onion: bool
) -> None:
    """ISS 1644: `inbound_onion` is whether the bind is among `m_onion_binds`.

    The tag moves the peer's network, and with it the `getaddr` cache key,
    and takes `-whitelist` from it, a Tor peer arriving from the daemon's
    address.
    """
    tagged, plain = get_random_port(), get_random_port()
    manager = a_manager(bind=[f"127.0.0.1:{tagged}=onion", f"127.0.0.1:{plain}"])
    manager.whitelist = Whitelist.parse(["127.0.0.1"])
    manager.start()
    wait_until_listening(manager)
    reached = tagged if onion else plain
    with closing(socket.create_connection(("127.0.0.1", reached), timeout=20)):
        wait_until(lambda: 0 in manager.pending_connections)
        conn = manager.pending_connections[0]
        assert conn.inbound_onion is onion
        assert conn.connected_through_network == (
            Network.ONION if onion else Network.UNROUTABLE
        )
        assert conn.addr_cache_key == (
            BIP155Network.TORV3 if onion else BIP155Network.IPV4,
            "127.0.0.1",
            reached,
        )
        assert (NetPermissionFlags.NO_BAN in conn.permissions) is not onion
        manager.stop()
        manager.join(timeout=10)


def test_a_wildcard_onion_bind_tags_nothing(a_manager: AManagerFactory) -> None:
    """ISS 1644: the tag is read off the accepted socket's own address.

    Core looks `GetBindAddress(*sock)` up in `m_onion_binds`; it is a
    concrete address, never the `0.0.0.0` the listener is bound to.
    """
    tagged = get_random_port()
    manager = a_manager(bind=[f"0.0.0.0:{tagged}=onion"])
    manager.start()
    wait_until_listening(manager)
    with closing(socket.create_connection(("127.0.0.1", tagged), timeout=20)):
        wait_until(lambda: 0 in manager.pending_connections)
        assert manager.pending_connections[0].inbound_onion is False
        manager.stop()
        manager.join(timeout=10)


def test_a_whitelisted_host_on_an_onion_listener_is_refused_where_banned(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1644: no `-whitelist` entry is read for a peer on an onion bind."""
    tagged = get_random_port()
    manager = a_manager(bind=[f"127.0.0.1:{tagged}=onion"])
    manager.ban_man.ban(a_subnet("127.0.0.1"))
    manager.whitelist = Whitelist.parse(["127.0.0.1"])
    manager.start()
    wait_until_listening(manager)
    with closing(socket.create_connection(("127.0.0.1", tagged), timeout=20)) as peer:
        assert peer.recv(4096) == b""
        assert manager.last_connection_id == -1
        manager.stop()
        manager.join(timeout=10)


def test_a_dialled_connection_has_no_cache_key(a_manager: AManagerFactory) -> None:
    """ISS 1478: an outbound connection's `addr_cache_key` stays `None`.

    `getaddr` never answers one (`callbacks.py`), so `create_connection`
    is never given a `local_address` to build one from for it.
    """
    manager = a_manager()
    ours, theirs = socket.socketpair()
    address = peer_address("1.2.3.4", 18444)

    async def create() -> None:
        manager.create_connection(ours, address, inbound=False)
        (conn,) = manager.pending_connections.values()
        assert conn.addr_cache_key is None
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)

    with ours, theirs:
        manager.loop.run_until_complete(create())


def test_a_discouraged_host_is_refused_where_it_would_fill_the_last_slot(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1078: with one inbound slot, a discouraged host is refused outright.

    `max_connections=12` leaves one inbound slot, and Core refuses a
    discouraged peer once `nInbound + 1 >= m_max_inbound`: here with no
    peer held at all, from a port other than the one discouraged. A
    host that is not discouraged takes the same slot.
    """
    port = get_random_port()
    manager = a_manager(port=port, max_connections=12)
    manager.discourage(peer_address("1.2.3.4", 18444))
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, refused = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(refused))
        # closed before `create_connection`, so nothing was sent to it
        assert refused.recv(4096) == b""
        assert manager.last_connection_id == -1
        assert ("net", "connection from 1.2.3.4:50000 dropped (discouraged)") in logged
        _, accepted = land_an_inbound_peer(manager, "1.2.3.5", 50000)
        peers.enter_context(closing(accepted))
        # ISS 1504: `create_connection` increments `last_connection_id`
        # before it stores the connection in `pending_connections` --
        # waiting on the id alone races the store, on load, between
        # this thread's read and the manager thread's write.
        wait_until(lambda: 0 in manager.pending_connections)
        assert not manager.pending_connections[0].prefer_evict
        manager.stop()
        manager.join(timeout=10)


def test_a_discouraged_host_with_slots_to_spare_is_accepted_to_evict_first(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1078: short of the last slot, a discouraged host is `prefer_evict`.

    `max_connections=13` leaves two inbound slots. The first discouraged
    peer is accepted, as Core's `prefer_evict`, which its eviction
    candidate carries; a second one is refused with one slot still free,
    since it would take the last.
    """
    port = get_random_port()
    manager = a_manager(port=port, max_connections=13)
    assert manager.max_inbound == 2
    manager.discourage(peer_address("1.2.3.4", 18444))
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, first = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(first))
        # ISS 1504: waits on the store itself, not the id alone --
        # `create_connection` increments `last_connection_id` before it
        # stores the connection.
        wait_until(lambda: 0 in manager.pending_connections)
        conn = manager.pending_connections[0]
        assert conn.prefer_evict
        assert manager_module._eviction_candidate(conn).prefer_evict
        _, second = land_an_inbound_peer(manager, "1.2.3.4", 50001)
        peers.enter_context(closing(second))
        assert second.recv(4096) == b""
        assert manager.last_connection_id == 0
        manager.stop()
        manager.join(timeout=10)


def test_a_discouraged_host_knocking_on_a_full_manager_evicts_nobody(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1078: the discouraged refusal comes before any eviction, as in Core.

    `max_connections=13` leaves two inbound slots, both held here. An
    eviction tried ahead of the refusal would drop an honest peer for a
    newcomer that is then refused anyway, so the selector is replaced by
    a recorder, and nothing may reach it: whichever peer it would name,
    asking at all is the order Core does not take.
    """
    port = get_random_port()
    manager = a_manager(port=port, max_connections=13)
    assert manager.max_inbound == 2
    manager.discourage(peer_address("1.2.3.4", 18444))
    selections: list[Iterable[EvictionCandidate]] = []
    monkeypatch.setattr(manager_module, "select_node_to_evict", selections.append)
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, held = land_an_inbound_peer(manager, "1.2.3.5", 50000)
        peers.enter_context(closing(held))
        wait_until(lambda: manager.last_connection_id == 0)
        _, held = land_an_inbound_peer(manager, "1.2.3.6", 50000)
        peers.enter_context(closing(held))
        wait_until(lambda: manager.last_connection_id == 1)
        _, refused = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(refused))
        assert refused.recv(4096) == b""
        assert manager.last_connection_id == 1
        assert sorted(manager.pending_connections) == [0, 1]
        assert not selections
        assert not any(line.startswith("selected inbound") for _, line in logged)
        assert ("net", "connection from 1.2.3.4:50000 dropped (discouraged)") in logged
        manager.stop()
        manager.join(timeout=10)


def test_an_eviction_candidate_reads_relay_off_the_version_message() -> None:
    """ISS 1064: the relay flag comes from `version`, not a later write.

    `callbacks.version` sets `version_message` before `relay_tx`, so a
    connection between the two writes still holds `relay_tx`'s default.
    """
    conn = a_conn(1, inbound=True, relay_tx=True)
    conn.__dict__.update(
        connected_time=0,
        min_ping_time=0.0,
        last_novel_block_time=0,
        last_novel_tx_time=0,
        has_all_wanted_services=False,
        keyed_net_group=0,
        prefer_evict=False,
        version_message=None,
    )
    assert not manager_module._eviction_candidate(conn).relay_txs
    conn.version_message = SimpleNamespace(is_relay_requested=False)
    assert not manager_module._eviction_candidate(conn).relay_txs
    conn.version_message = SimpleNamespace(is_relay_requested=True)
    assert manager_module._eviction_candidate(conn).relay_txs


@pytest.mark.parametrize(
    ("max_connections", "percent", "share"),
    [
        # Core's defaults: half of 189 inbound slots, truncated
        (DEFAULT_MAX_PEER_CONNECTIONS, DEFAULT_FULL_RELAY_INBOUND_PCT, 94),
        (15, 50, 2),
        (15, 100, 4),
        (15, 0, 0),
        (5, 50, 0),
    ],
)
def test_the_relay_share_is_counted_the_way_core_counts_it(
    a_manager: AManagerFactory, *, max_connections: int, percent: int, share: int
) -> None:
    """ISS 1769: `m_max_inbound_full_relay`, a truncated share of inbound."""
    manager = a_manager(max_connections=max_connections, inbound_relay_percent=percent)
    assert manager.max_inbound_full_relay == share


def _an_inbound_peer(conn_id: int, *, relay: bool, **attributes: Any) -> Any:
    """Build an inbound `a_conn` that asked, or not, for transactions.

    It carries what `_eviction_candidate` reads; `**attributes` goes to
    `a_conn`.
    """
    conn = a_conn(conn_id, **{"inbound": True, **attributes})
    conn.__dict__.update(
        min_ping_time=0.0,
        last_novel_block_time=0,
        last_novel_tx_time=0,
        has_all_wanted_services=False,
        keyed_net_group=conn_id,
        prefer_evict=False,
        version_message=SimpleNamespace(is_relay_requested=relay),
    )
    return conn


def test_a_tx_relay_peer_past_the_share_evicts_one_of_its_kind_only(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1769: Core's `EvictTxPeerIfFull`, with the new peer protected.

    `max_connections=15` leaves four inbound slots, two of them for
    peers that relay transactions. Two such peers fill the share, so
    nothing is asked of the selector; a third, pending, goes past it.
    The selector is then offered every connection that relays
    transactions but the protected one: an outbound one included, as
    Core's own list does, `select_node_to_evict` keeping it out. Neither
    an inbound peer that relays nothing nor a closing one is offered,
    or counted.
    """
    quiet = _an_inbound_peer(4, relay=False)
    manager = a_manager(
        [
            _an_inbound_peer(1, relay=True),
            _an_inbound_peer(2, relay=True),
            quiet,
            _an_inbound_peer(5, relay=True, status=P2pConnStatus.Closed),
            _an_inbound_peer(6, relay=True, inbound=False),
        ],
        max_connections=15,
    )
    assert manager.max_inbound_full_relay == 2
    offered: list[set[int]] = []

    def select(candidates: Iterable[EvictionCandidate]) -> int:
        ids = {candidate.id for candidate in candidates}
        offered.append(ids)
        return min(ids)

    monkeypatch.setattr(manager_module, "select_node_to_evict", select)
    assert manager.evict_tx_peer_if_full()
    assert not offered
    manager.pending_connections[3] = _an_inbound_peer(3, relay=True)
    assert manager.evict_tx_peer_if_full(protect_peer=3)
    assert offered == [{1, 2, 6}]
    assert 1 not in manager.connections
    assert quiet.stopped == []
    assert 4 in manager.connections
    assert 3 in manager.pending_connections


def test_a_tx_relay_peer_past_the_share_with_none_to_evict_is_answered_false(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1769: every peer protected, so `EvictTxPeerIfFull` answers false.

    The real selector: two candidates are both kept by its protections,
    so it names nobody, and nobody is dropped.
    """
    manager = a_manager(
        [_an_inbound_peer(1, relay=True), _an_inbound_peer(2, relay=True)],
        max_connections=13,
    )
    assert manager.max_inbound_full_relay == 1
    assert not manager.evict_tx_peer_if_full(protect_peer=2)
    assert sorted(manager.connections) == [1, 2]


def test_an_outbound_connection_takes_no_inbound_slot(
    a_manager: AManagerFactory,
) -> None:
    """Only `inbound` connections are counted against `max_inbound`."""
    manager = a_manager([a_conn(1)], max_connections=12)
    assert manager._inbound_count() == 0
    manager.pending_connections[2] = a_conn(2, inbound=True)
    assert manager._inbound_count() == 1


def test_an_inbound_peer_past_verack_still_holds_its_slot(
    a_manager: AManagerFactory,
) -> None:
    """A promoted inbound peer counts, not only a pending one.

    The peer that completes the handshake and stays is the one that
    holds a slot longest, so `connections` is counted as well as
    `pending_connections`.
    """
    manager = a_manager([a_conn(1, inbound=True)], max_connections=12)
    assert manager._inbound_count() == 1


def test_a_failed_ipv6_bind_does_not_stop_the_ipv4_listener(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An IPv6 bind failure still leaves the IPv4 listener accepting peers.

    A host with no IPv6 route or support: not fatal, on the reasoning
    `_bind`'s docstring cites from Core's own `InitBinds`.
    """
    port = get_random_port()
    manager = a_manager(port=port)
    real_bind_one = manager._bind_one

    def refuses_ipv6(
        family: socket.AddressFamily, host: str, port: int | None = None
    ) -> socket.socket:
        if family == socket.AF_INET6:
            # OSError, not a class of this tree's own (TRY003): `_bind`
            # itself catches `OSError`, so a double standing in for what
            # the real socket module raises has to raise that type, not
            # a lookalike `_bind` does not catch
            raise OSError("no ipv6 route")  # noqa: TRY003
        return real_bind_one(family, host, port)

    # `_bind_one` and not `socket.socket`: the Proactor loop's `recv` asks
    # `isinstance(conn, socket.socket)`, so a function in that name ends
    # every accepted connection on Windows with a `TypeError`.
    # `test_a_failed_bind_says_which_call_failed_and_why_as_core_does`
    # covers a socket that cannot be opened.
    monkeypatch.setattr(manager, "_bind_one", refuses_ipv6)
    manager.start()
    wait_until_listening(manager)
    # held open across the stop rather than closed by a `with`, on
    # `test_stopping_a_running_manager_stops_the_connections_it_holds`'s
    # own reasoning: a connection the far side closes first and one this
    # manager's `stop` closes are otherwise indistinguishable here
    with closing(socket.create_connection(("127.0.0.1", port), timeout=20)):
        wait_until(lambda: manager.pending_connections)
        manager.stop()
        manager.join(timeout=10)


def test_a_manager_that_cannot_bind_never_says_it_is_listening(
    a_manager: AManagerFactory,
) -> None:
    """`listening` is never set where the bind that would set it fails.

    Set after the bind and not before it, which is the whole of what a
    caller waiting on the event is told: a manager whose bind failed
    never reaches the line that sets it. Its thread ends instead, which
    `wait_until_listening` reports at once (btclib-org/btclib-node#1361).
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        # every interface: Windows lets `P2pManager`'s every-interface
        # bind succeed beside a socket that holds only loopback
        taken.bind(("", 0))
        taken.listen()
        manager = a_manager(port=taken.getsockname()[1])
        manager.start()
        try:
            with pytest.raises(ListenerEndedError, match="ended without listening"):
                wait_until_listening(manager, timeout=10)
            assert not manager.listening.is_set()
        finally:
            manager.stop()
            manager.join(timeout=10)


def test_a_manager_that_cannot_bind_stops_being_alive(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#88: a bind failure does not vanish into a future nobody reads.

    A `server` binding inside itself, scheduled through
    `run_coroutine_threadsafe`, would leave a taken port's `OSError` in
    a returned `concurrent.futures.Future` nobody reads, and the manager
    thread would run on, `is_alive()` true over a listener that never
    came up. `_bind` runs in `run` itself, before `run_forever`, so the
    same `OSError` ends `run` -- this thread's own target -- and
    `start_listener` answers that it is not listening.

    Why is kept as `bind_error` and logged, in Core's words for the error
    the platform answers, which `taken_port_bind_error` says.
    """
    logged: list[str] = []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        # every interface: Windows lets `P2pManager`'s every-interface
        # bind succeed beside a socket that holds only loopback
        taken.bind(("", 0))
        taken.listen()
        port = taken.getsockname()[1]
        # Without a `-bind` the node first binds an `=onion` listener on
        # `port + 1`, which another process may hold
        # (btclib-org/btclib-node#1785).
        manager = a_manager(port=port, bind=[f"0.0.0.0:{port}"])
        monkeypatch.setattr(manager.logger, "exception", logged.append)
        assert not manager.start_listener()
        wait_until(lambda: not manager.is_alive())
    assert manager.bind_error is not None
    assert taken_port_bind_error(port).fullmatch(manager.bind_error)
    assert logged == [manager.bind_error]
    assert not manager.listening.is_set()


class RefusingSocket:
    """A listening socket's stand-in whose `refused` call raises `error`."""

    def __init__(self, refused: str, error: OSError) -> None:
        """Refuse `refused` -- "bind" or "listen" -- with `error`."""
        self.refused = refused
        self.error = error
        self.closed = False
        self.bound: list[Any] = []

    def setsockopt(self, *args: Any) -> None:
        """Accept any option, as a real socket does these."""

    def bind(self, address: Any) -> None:
        """Record `address`, and raise `error` if `bind` is what is refused."""
        self.bound.append(address)
        self._refuse_if("bind")

    def listen(self) -> None:
        """Raise `error` if `listen` is what is refused."""
        self._refuse_if("listen")

    def _refuse_if(self, call: str) -> None:
        if self.refused == call:
            raise self.error

    def close(self) -> None:
        """Record that `_bind_one` closed this socket."""
        self.closed = True


# CPython's own text for `WSAEACCES`, as the windows-latest runner printed it
_WINSOCK_TEXT = (
    "An attempt was made to access a socket in a way forbidden by its access"
    " permissions"
)


def a_winsock_error(number: int, winerror: int) -> OSError:
    """Build a Windows socket call's error: `errno` renumbered, `winerror` not.

    Settable on any platform, which is how the Windows number is reached here.
    """
    error = OSError(number, _WINSOCK_TEXT)
    error.winerror = winerror  # type: ignore[attr-defined]
    return error


@pytest.mark.parametrize(
    ("refused", "family", "host", "error", "message"),
    [
        (
            "socket",
            socket.AF_INET,
            "0.0.0.0",  # noqa: S104
            OSError(errno.EMFILE, "Too many open files"),
            (
                "Couldn't open socket for incoming connections (socket returned"
                f" error Too many open files ({errno.EMFILE}))"
            ),
        ),
        (
            "bind",
            socket.AF_INET6,
            "::",
            OSError(errno.EADDRINUSE, "Address already in use"),
            (
                "Unable to bind to [::]:8333 on this computer."
                " btclib-node is probably already running."
            ),
        ),
        (
            "bind",
            socket.AF_INET,
            "0.0.0.0",  # noqa: S104
            OSError(errno.EACCES, "Permission denied"),
            (
                "Unable to bind to 0.0.0.0:8333 on this computer (bind returned"
                f" error Permission denied ({errno.EACCES}))"
            ),
        ),
        (
            "bind",
            socket.AF_INET,
            "0.0.0.0",  # noqa: S104
            a_winsock_error(errno.EACCES, 10013),
            (
                "Unable to bind to 0.0.0.0:8333 on this computer (bind returned"
                f" error {_WINSOCK_TEXT} (10013))"
            ),
        ),
        (
            "listen",
            socket.AF_INET,
            "0.0.0.0",  # noqa: S104
            OSError(errno.EOPNOTSUPP, "Operation not supported"),
            (
                "Listening for incoming connections failed (listen returned"
                f" error Operation not supported ({errno.EOPNOTSUPP}))"
            ),
        ),
    ],
)
def test_a_failed_bind_says_which_call_failed_and_why_as_core_does(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    refused: str,
    family: socket.AddressFamily,
    host: str,
    error: OSError,
    message: str,
) -> None:
    """`_bind_one` raises the message Core's `CConnman::BindListenPort` sets.

    A taken port, any other `bind` error, a failed `listen` and a socket
    that could not be opened each have a message of their own there
    (`src/net.cpp:3387-3453`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag), and an IPv6 address is written in brackets. The socket is
    closed whenever it was opened.
    """
    manager = a_manager(port=8333)
    stand_in = RefusingSocket(refused, error)

    def a_socket(*args: Any) -> RefusingSocket:
        if refused == "socket":
            raise error
        return stand_in

    monkeypatch.setattr(socket, "socket", a_socket)
    with pytest.raises(OSError, match=re.escape(message)) as excinfo:
        manager._bind_one(family, host)
    assert str(excinfo.value) == message
    assert excinfo.value.__cause__ is error
    assert stand_in.closed is (refused != "socket")


def test_an_ipv6_host_is_bound_with_its_scope() -> None:
    """ISS 2152: the 4-tuple `bind` reads a scope from, the scope apart.

    CPython reads `fe80::1%3` in a 2-tuple at scope 0, and the bind of a
    link-local address there fails.
    """
    scoped = IPv6Address("fe80::1%3")
    assert socket_address(scoped, 5) == ("fe80::1", 5, 0, 3)
    assert socket_address(IPv6Address("::1"), 5) == ("::1", 5, 0, 0)
    assert socket_address(IPv4Address("127.0.0.1"), 5) == ("127.0.0.1", 5)


def test_bind_one_binds_an_ipv6_host_with_its_scope(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 2165: `bind` receives `socket_address`'s 4-tuple, on every platform.

    The stand-in records the address and refuses it, so no interface here
    has to hold `fe80::1`.
    """
    manager = a_manager(port=8333)
    error = OSError(errno.EADDRNOTAVAIL, "Can't assign requested address")
    stand_in = RefusingSocket("bind", error)
    monkeypatch.setattr(socket, "socket", lambda *_: stand_in)
    with pytest.raises(OSError, match=r"^Unable to bind to \[fe80::1%3\]:7 "):
        manager._bind_one(socket.AF_INET6, "fe80::1%3", 7)
    assert stand_in.bound == [("fe80::1", 7, 0, 3)]


def test_a_listening_ipv6_socket_carries_cores_options(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 2163: `IPV6_V6ONLY`, and `IPV6_PROTECTION_LEVEL` on Windows.

    Core's `CConnman::BindListenPort` sets both on an IPv6 socket
    (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag). No
    failure to set the second is logged, on any platform: a set refused
    on Windows would be logged and leave the default.
    """
    manager = a_manager(port=8333)
    infos: list[tuple[object, ...]] = []
    monkeypatch.setattr(manager.logger, "info", lambda *args: infos.append(args))
    with closing(manager._bind_one(socket.AF_INET6, "::1", 0)) as server_socket:
        assert server_socket.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY)
        if sys.platform == "win32":  # pragma: no cover -- windows-latest
            level = server_socket.getsockopt(socket.IPPROTO_IPV6, IPV6_PROTECTION_LEVEL)
            assert level == PROTECTION_LEVEL_UNRESTRICTED
    assert not [args for args in infos if "IPV6_PROTECTION_LEVEL" in args]


@pytest.mark.parametrize(
    ("family", "host"),
    [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")],
    ids=["ipv4", "ipv6"],
)
def test_the_protection_level_is_set_on_windows_and_its_failure_logged(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    family: socket.AddressFamily,
    host: str,
) -> None:
    """ISS 2163: `IPV6_PROTECTION_LEVEL` on an IPv6 socket, before `bind`.

    `CConnman::BindListenPort` sets it on Windows, logs a failure at info
    and goes on (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag). The module reads Windows as its platform, and the stand-in
    records each call and refuses this option, so any platform runs it.
    """
    manager = a_manager(port=8333)
    infos: list[tuple[object, ...]] = []
    monkeypatch.setattr(manager.logger, "info", lambda *args: infos.append(args))
    monkeypatch.setattr(manager_module, "sys", SimpleNamespace(platform="win32"))
    calls: list[object] = []
    unrestricted = (socket.IPPROTO_IPV6, IPV6_PROTECTION_LEVEL)

    class Recording(socket.socket):
        """A socket recording its options and `bind`, refusing one option."""

        @override
        def setsockopt(self, level: int, optname: int, value: Any, *rest: Any) -> None:
            calls.append((level, optname, value))
            if (level, optname) == unrestricted:
                raise OSError(errno.ENOPROTOOPT, "Protocol not available")

        @override
        def bind(self, address: Any, /) -> None:
            calls.append("bind")
            super().bind(address)

    monkeypatch.setattr(socket, "socket", Recording)
    with closing(manager._bind_one(family, host, 0)) as server_socket:
        assert server_socket.getsockname()[1]
    expected: list[object] = [(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)]
    logged: list[tuple[object, ...]] = []
    if family == socket.AF_INET6:
        expected.extend(
            [
                (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1),
                # the numbers of the Windows SDK's `ws2ipdef.h` (10.0.28000.0)
                (socket.IPPROTO_IPV6, 23, 10),
            ]
        )
        line = "Error setting %s on socket: %s, continuing anyway"
        text = f"Protocol not available ({errno.ENOPROTOOPT})"
        logged.append((line, "IPV6_PROTECTION_LEVEL", text))
    assert calls == [*expected, "bind"]
    assert infos == logged


@pytest.mark.parametrize(
    ("family", "host"),
    [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")],
    ids=["ipv4", "ipv6"],
)
def test_an_option_core_passes_over_is_logged_at_info(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    family: socket.AddressFamily,
    host: str,
) -> None:
    """ISS 2274: `SO_REUSEADDR` or `IPV6_V6ONLY` refused, and the socket bound.

    `CConnman::BindListenPort` logs either at info and goes on
    (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
    """
    manager = a_manager(port=8333)
    infos: list[tuple[object, ...]] = []
    monkeypatch.setattr(manager.logger, "info", lambda *args: infos.append(args))
    refused = {
        (socket.SOL_SOCKET, socket.SO_REUSEADDR),
        (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY),
    }

    class Refusing(socket.socket):
        """A socket refusing the two options Core passes over."""

        @override
        def setsockopt(self, level: int, optname: int, value: Any, *rest: Any) -> None:
            # `IPV6_PROTECTION_LEVEL`, set and not refused
            if (level, optname) not in refused:  # pragma: no cover -- Windows alone
                super().setsockopt(level, optname, value, *rest)
                return
            raise OSError(errno.ENOPROTOOPT, "Protocol not available")

    monkeypatch.setattr(socket, "socket", Refusing)
    with closing(manager._bind_one(family, host, 0)) as server_socket:
        assert server_socket.getsockname()[1]
    names = ["SO_REUSEADDR"]
    if family == socket.AF_INET6:
        names.append("IPV6_V6ONLY")
    line = "Error setting %s on socket: %s, continuing anyway"
    text = f"Protocol not available ({errno.ENOPROTOOPT})"
    assert infos == [(line, name, text) for name in names]


def _binds(host: IPv6Address, scope: int) -> bool:
    """Answer whether a socket binds `host` at `scope`."""
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((str(host), 0, 0, scope))
        except OSError:
            return False
    return True


@pytest.fixture
def a_scoped_link_local() -> tuple[IPv6Address, int, str]:
    """Return a link-local address of this host, its scope and interface name.

    The candidates are the link-local addresses `local_addresses` lists,
    and `fe80::1`, which macOS's `lo0` holds. Each is tried at every
    interface's index, and the first that binds is the answer. The test
    is skipped where none binds.
    """
    candidates = [
        *(
            host
            for host in local_addresses()
            if isinstance(host, IPv6Address) and host.is_link_local
        ),
        IPv6Address("fe80::1"),
    ]
    found = next(
        (
            (host, index, name)
            for host in candidates
            for index, name in socket.if_nameindex()
            if _binds(host, index)
        ),
        None,
    )
    if found is None:  # pragma: no cover -- a host with no link-local address
        pytest.skip("no link-local IPv6 address binds on this host")
    return found


@pytest.mark.parametrize(
    "by_name",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform == "win32",
                reason="the resolver's own forms",
            ),
        ),
    ],
)
def test_a_scoped_link_local_bind_listens_at_its_scope(
    a_manager: AManagerFactory,
    a_scoped_link_local: tuple[IPv6Address, int, str],
    *,
    by_name: bool,
) -> None:
    """ISS 2165: a `-bind` of a link-local address listens at its scope.

    The scope is written as an interface's index or, where `getaddrinfo`
    reads one, as its name. Core's `BindListenPort` (`src/net.cpp`) binds
    at it through `CService::GetSockAddr` (`src/netaddress.cpp`), both at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag.
    """
    host, index, name = a_scoped_link_local
    port = get_random_port()
    scope = name if by_name else index
    manager = a_manager(port=port, bind=[f"[{host}%{scope}]:{port}"])
    sockets = manager._bind()
    try:
        assert [(s.getsockname()[1], s.getsockname()[3]) for s in sockets] == [
            (port, index)
        ]
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_bind_address_writes_an_ipv6_scope(a_manager: AManagerFactory) -> None:
    """ISS 2266: `addrbind` carries the scope of an `AF_INET6` socket's address.

    Core's `GetBindAddress` reads it from `sin6_scope_id` through
    `CService::SetSockAddr` (`src/netbase.cpp`, `src/netaddress.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag).
    """
    bound = SimpleNamespace(
        family=socket.AF_INET6, getsockname=lambda: ("fe80::1", 8333, 0, 3)
    )
    assert a_manager()._bind_address(cast("socket.socket", bound)) == (
        "[fe80::1%3]:8333"
    )


def _connects(host: IPv6Address, scope: int) -> bool:
    """Answer whether a socket at `host` and `scope` is reached in a second."""
    with (
        socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener,
        socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as dialler,
    ):
        try:
            listener.bind((str(host), 0, 0, scope))
            listener.listen()
            dialler.settimeout(1)
            dialler.connect(listener.getsockname())
        except OSError:
            return False
    return True


def test_an_address_this_host_does_not_hold_is_not_reached() -> None:
    """`_connects` answers False where the bind fails.

    `2001:db8::1` is reserved for documentation (RFC 3849), so no
    interface holds it unless configured to. A bind to an address no
    interface holds fails at once with `EADDRNOTAVAIL`, or Windows'
    `WSAEADDRNOTAVAIL`, before any connection is tried. Linux binds one
    under `ip_nonlocal_bind` or `IPV6_FREEBIND`, both off by default.
    """
    assert not _connects(IPv6Address("2001:db8::1"), 0)


@pytest.fixture
def a_reachable_link_local() -> tuple[IPv6Address, int]:
    """Return a link-local address of this host a socket reaches, and its scope.

    As `a_scoped_link_local`, with `fe80::1` tried first and a connection
    asked of each: a tunnel's own link-local address binds and is never
    reached. The test is skipped where none is.
    """
    candidates = [
        IPv6Address("fe80::1"),
        *(
            host
            for host in local_addresses()
            if isinstance(host, IPv6Address) and host.is_link_local
        ),
    ]
    found = next(
        (
            (host, index)
            for host in candidates
            for index, _ in socket.if_nameindex()
            if _connects(host, index)
        ),
        None,
    )
    if found is None:  # pragma: no cover -- a host with no link-local address
        pytest.skip("no link-local IPv6 address is reached on this host")
    return found


def test_both_ends_of_a_scoped_link_local_connection_bind_at_its_scope(
    a_manager: AManagerFactory,
    a_reachable_link_local: tuple[IPv6Address, int],
) -> None:
    """ISS 2266: either end of a link-local connection binds at its scope.

    Measured on bitcoind v32.1.0 on macOS: an inbound peer over `lo0`
    answers `"addrbind": "[fe80::1%1]:38267"`, and the manual peer that
    dialled it `"addrbind": "[fe80::1%1]:59335"`.
    """
    host, index = a_reachable_link_local
    manager = a_manager()
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener:
        listener.bind((str(host), 0, 0, index))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as dialled:
            dialled.settimeout(20)
            dialled.connect((str(host), port, 0, index))
            accepted, _ = listener.accept()
            with accepted:
                assert manager._bind_address(accepted) == f"[{host}%{index}]:{port}"
                assert manager._bind_address(dialled) == (
                    f"[{host}%{index}]:{dialled.getsockname()[1]}"
                )


def test_an_inbound_peer_keeps_the_scope_it_was_accepted_from(
    a_manager: AManagerFactory,
) -> None:
    """ISS 2266: `scope_id` is the fourth element of the accepted address.

    BIP155 has no room for it, so `address` cannot hold it. Core's
    `AcceptConnection` reads it through `CService::SetSockAddr`
    (`src/net.cpp`, `src/netaddress.cpp`, at bitcoin/bitcoin@f0de87f040,
    the v32.1 tag). A v4 peer has none.
    """
    manager = a_manager(port=get_random_port())
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        for host, scope in [("fe80::1", 3), ("1.2.3.4", None)]:
            _, theirs = land_an_inbound_peer(manager, host, 50000, scope=scope)
            peers.enter_context(closing(theirs))
        wait_until(lambda: len(manager.pending_connections) == 2)
        pending = manager.pending_connections
        assert [pending[0].scope_id, pending[1].scope_id] == [3, 0]
        manager.stop()
        manager.join(timeout=10)


def test_a_manager_dials_the_address_it_is_given(a_manager: AManagerFactory) -> None:
    """`connect` reaches the manager's loop and dials the address it is given.

    `connect` is called from the node's thread and hands the dial to
    the manager's own loop. Dialled at itself, so what comes back is
    both ends of one connection: the one this node opened and the one
    it accepted.
    """
    port = get_random_port()
    manager = a_running_manager(a_manager, port)
    try:
        wait_until_listening(manager)
        manager.connect(peer_address("127.0.0.1", port))
        # both ends are real `Connection`s speaking the protocol to each
        # other, but nothing here drains `handshake_messages` to answer
        # either `version` with a `verack`, so both stay pending
        wait_until(lambda: len(manager.pending_connections) == 2)
        inbound = [conn.inbound for conn in manager.pending_connections.values()]
        assert sorted(inbound) == [False, True]
        # the `-connect`/`-addnode` route: no end of it is automatic
        assert not any(conn.automatic for conn in manager.pending_connections.values())
    finally:
        manager.stop()
        manager.join(timeout=10)


def test_a_message_sent_on_a_running_connection_reaches_the_peer(
    a_manager: AManagerFactory,
) -> None:
    """`Connection.send`, crossing from the node's thread, reaches the wire.

    `Connection.send` is called from the node's thread and hands the write to
    the manager's loop; nothing else in these tests crosses that line, and a
    message that never leaves is a peer that goes quiet for no reason.
    """
    port = get_random_port()
    manager = a_running_manager(a_manager, port)
    try:
        wait_until_listening(manager)
        with socket.create_connection(("127.0.0.1", port), timeout=20) as peer:
            # `Connection.send` is not gated on the manager's own dicts,
            # so a raw peer's connection reaching only `pending_connections`
            # sends exactly as well as one promoted to `connections` would
            wait_until(lambda: manager.pending_connections)
            (conn,) = manager.pending_connections.values()
            conn.send(Ping(7))
            # bounded by the socket's own timeout, so a ping that never
            # arrives is a failure rather than a test that never ends
            peer.settimeout(20)
            received = b""
            while b"ping" not in received:
                chunk = peer.recv(4096)
                assert chunk
                received += chunk
    finally:
        manager.stop()
        manager.join(timeout=10)


def test_a_manager_left_running_is_stopped_by_whoever_built_it(
    a_manager: AManagerFactory,
) -> None:
    """A manager left running is exactly what the `a_manager` fixture cleans up.

    Deliberately not stopped here. A manager thread outliving its test
    is non-daemon, so a test that fails before reaching its own stop
    would hold the run open instead of failing it -- the fixture is
    where that is caught, and this is the test that proves it does.
    """
    manager = a_running_manager(a_manager, get_random_port())
    wait_until_listening(manager)
    assert manager.is_alive()


def test_stopping_a_running_manager_stops_the_connections_it_holds(
    a_manager: AManagerFactory,
) -> None:
    """`stop` closes the manager's connections and loop, clears `listening`."""
    port = get_random_port()
    manager = a_running_manager(a_manager, port)
    wait_until_listening(manager)
    # held open across the stop rather than closed by a `with`: a
    # connection this manager closed and one that ended because the far
    # side went away are indistinguishable afterwards. A wait that times
    # out before the stop below leaves the manager to the fixture, which
    # stops what it finds running.
    with closing(socket.create_connection(("127.0.0.1", port), timeout=20)):
        # a raw peer, never past the handshake, so `stop` has to reach
        # it through `pending_connections` rather than `connections`
        wait_until(lambda: manager.pending_connections)
        (conn,) = manager.pending_connections.values()
        manager.stop()
        manager.join(timeout=10)
    assert conn.status == P2pConnStatus.Closed
    assert manager.loop.is_closed()
    # and the flag goes back to meaning what it says: waiting for a
    # stopped manager to listen would otherwise return at once, on a
    # socket that is closed
    assert not manager.listening.is_set()


def test_stop_closes_a_connection_accepted_in_its_own_race_window(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#312: a connection accepted in `stop`'s own race window is still closed.

    A connection `server()`'s own accept loop creates between `stop()`
    scheduling `loop.stop` and that actually being delivered must still
    be closed, whether or not its own `run()` task ever gets a chance
    to execute before being cancelled.

    `create_connection` is called from `is_alive`, standing in for
    `server()`'s own accept loop landing one more connection in exactly
    that window -- `stop()` asks it between scheduling `loop.stop` and
    waiting for the thread, which is the window itself.

    Not from `join`, which is inside the same window but is only reached
    while the thread is still running: a manager whose loop has already
    stopped by the time `stop()` looks skips it, and the hook hung there
    never runs at all. That is a test which passes for the wrong reason
    on an idle machine and fails on a loaded one, and the run that caught
    it reported this test's own `create_connection` line as uncovered,
    which is what says the hook and not the manager was at fault.
    """
    port = get_random_port()
    manager = a_running_manager(a_manager, port)
    wait_until_listening(manager)

    ours, theirs = socket.socketpair()
    address = peer_address("127.0.0.1", 18444)
    real_is_alive = manager.is_alive
    landed: list[bool] = []

    def is_alive_after_landing_one_more() -> bool:
        landed.append(True)
        manager.create_connection(ours, address, inbound=True)
        return real_is_alive()

    monkeypatch.setattr(manager, "is_alive", is_alive_after_landing_one_more)
    try:
        manager.stop()
    finally:
        theirs.close()
    # exactly once, asserted rather than guarded against: `stop()` asks
    # this one question, and `monkeypatch` has put the real one back
    # before the fixture asks its own
    assert landed == [True]
    # a closed socket's own fileno is -1; still >= 0 is still open
    assert ours.fileno() == -1


def test_the_listening_sockets_are_kept_before_listening_is_set(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1325: a thread `listening` wakes finds `_server_sockets` filled."""
    manager = a_manager(port=get_random_port())
    seen: list[list[socket.socket]] = []

    class Recording(threading.Event):
        @override
        def set(self) -> None:
            seen.append(list(manager._server_sockets))
            super().set()

    manager.listening = Recording()
    try:
        assert manager.start_listener()
        assert seen
        assert seen[0]
    finally:
        manager.stop()
        manager.join(timeout=10)


def test_stop_closes_the_listening_socket_even_if_the_accept_task_does_not(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`stop` closes the listening socket even where the accept task never ran.

    #312: `server`'s own `with server_socket:` is skipped outright where the
    cancellation reaches that task before its first step, the same
    fact the connection race above turns on -- a coroutine thrown into
    before it has a frame never enters its body. `stop` cancels every
    task it finds before letting the loop run again, so that is the
    ordinary case for a manager stopped before its loop stepped
    anything, and closing every one of `_server_sockets` is what
    answers it.

    `server` is replaced with a coroutine that never wraps its socket in
    a `with` at all: the same thing from the socket's point of view, and
    it does not have to win a race against the loop's first pass to be
    it -- the assertion below holds whether the loop ever steps this
    task or not.

    `entered` is waited on before `stop()` is called purely to pin
    coverage of the line below it: which side of that race actually
    happens is otherwise up to `run`'s own thread reaching
    `run_forever()` before or after this thread's own `stop()` schedules
    `loop.stop`, and the gate at a 100% floor goes red whenever the
    scheduler lands on the side that skips it (#917). Forcing the loop
    to have taken this task's first step before `stop` is ever called
    does not touch what the assertion below depends on: it holds
    regardless of that step, by the paragraph above.
    """
    port = get_random_port()
    manager = a_manager(port=port)
    entered: list[bool] = []

    async def server_without_a_with(
        loop: asyncio.AbstractEventLoop, server_socket: socket.socket
    ) -> None:
        entered.append(True)
        await asyncio.sleep(60)

    monkeypatch.setattr(manager, "server", server_without_a_with)
    manager.start()
    try:
        wait_until_listening(manager)
        sockets = list(manager._server_sockets)
        assert sockets
        wait_until(lambda: entered)
    finally:
        manager.stop()
        manager.join(timeout=10)
    assert all(s.fileno() == -1 for s in sockets)


def test_stop_closes_a_connection_that_arrives_while_it_is_draining(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#312: `stop` closes a connection `server`'s accept loop lands mid-drain.

    `run_until_complete` runs the loop, so a task `stop` has not cancelled yet
    goes on working through the drain. `server`'s accept loop is the one that
    matters: it takes what the kernel left in the listen backlog while
    `loop.stop` was in flight and hands it to `create_connection`, which
    registers a connection after the sweep has passed and gives it a task no
    snapshot taken before the drain holds. Nothing closes that socket and
    nothing ends that task, and the collector reports both against whichever
    test it reaches them in -- `Connection.run` pending at its own `sock_recv`,
    beside an unclosed socket.

    `create_connection` is called from the first `run_until_complete`, which is
    the only place `stop` runs the loop at all: deterministic where the real
    interleaving -- which of the loop's tasks the drain happens to reach first
    -- is not.
    """
    port = get_random_port()
    manager = a_running_manager(a_manager, port)
    wait_until_listening(manager)

    ours, theirs = socket.socketpair()
    address = peer_address("127.0.0.1", 18444)
    real_run_until_complete = manager.loop.run_until_complete
    arrived: list[bool] = []

    def draining_run_until_complete(future: Any) -> Any:
        if not arrived:
            arrived.append(True)
            manager.create_connection(ours, address, inbound=True)
        return real_run_until_complete(future)

    monkeypatch.setattr(manager.loop, "run_until_complete", draining_run_until_complete)
    try:
        manager.stop()
    finally:
        theirs.close()
    assert arrived
    # a closed socket's own fileno is -1; still >= 0 is still open
    assert ours.fileno() == -1
    # and nothing is left for the collector to find pending on a loop
    # that will never run again
    assert not asyncio.all_tasks(manager.loop)


def test_stop_closes_a_connection_queued_when_the_drain_begins(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#386: a connection queued as `stop`'s drain begins is still closed.

    `server`'s own task is what `stop`'s blanket sweep over
    `asyncio.all_tasks` reaches directly on every pass, `accept` not
    being a task of its own for it to reach instead -- not only through
    `server`'s task cascading a cancel onto it, which is what the
    neighbouring tests above and below this one turn on instead.

    `Task.cancel` on a task whose own awaited future is already done
    cannot cancel that future either: it forces `CancelledError` into
    the task's next step regardless -- but the item this test lands is
    in `accepted`'s own deque, not inside the future `Queue.get` awaits
    to be woken, so the discard costs it nothing, unlike a socket inside
    `loop.sock_accept`'s own future. `server`'s own `finally` is what
    closes whatever the discard still leaves behind.

    Landed into the live queue directly, via `P2pManager._accept_queues`,
    scheduled from the same window
    `test_stop_closes_a_connection_accepted_in_its_own_race_window` below
    already uses -- between `stop` scheduling `loop.stop` and waiting for the
    thread. `call_soon_threadsafe` queues behind that scheduling rather than
    ahead of it, so the manager's own loop sees `loop.stop` first and stops
    before ever stepping `server`'s own wakeup: the item is queued and the task
    that owns it is not, which is the same gap a landed kernel accept leaves for
    real.
    """
    port = get_random_port()
    manager = a_manager(port=port)
    manager.start()
    wait_until_listening(manager)
    server_socket = public_listener(manager)
    wait_until(lambda: server_socket in manager._accept_queues)

    ours, theirs = socket.socketpair()
    real_is_alive = manager.is_alive
    landed: list[bool] = []

    def is_alive_after_queueing_one() -> bool:
        landed.append(True)
        manager.loop.call_soon_threadsafe(
            manager._accept_queues[server_socket].put_nowait,
            (ours, ("127.0.0.1", 18444)),
        )
        return real_is_alive()

    monkeypatch.setattr(manager, "is_alive", is_alive_after_queueing_one)
    try:
        manager.stop()
    finally:
        theirs.close()
    # exactly once, asserted rather than guarded against: `stop()` asks
    # this one question, and `monkeypatch` has put the real one back
    # before the fixture asks its own
    assert landed == [True]
    # a closed socket's own fileno is -1; still >= 0 is still open
    assert ours.fileno() == -1


def test_stop_does_not_raise_on_a_manager_whose_thread_was_never_started(
    a_manager: AManagerFactory,
) -> None:
    """#368: `stop` does not raise on a manager whose thread was never started.

    A caller can create real tasks on `manager.loop` directly, without
    ever calling `start()`, and `asyncio.all_tasks(self.loop)` below
    reads non-empty regardless of whether `run_forever` was ever
    entered. `stop()`'s own first line,
    `call_soon_threadsafe(self.loop.stop)`, only schedules `loop.stop`;
    a loop that has never run has not delivered it, so draining those
    tasks through `run_until_complete` as this method's first ask of the
    loop since that scheduling would raise `RuntimeError('Event loop
    stopped before Future completed.')` -- the same failure a bind
    failure produces through the opposite precondition, `pending` empty
    rather than non-empty (#353). `stop_handle.cancel()` is what removes
    that failure, on this precondition as on every other
    `run_until_complete` in this method can be handed, cancelling the
    leftover scheduled call outright rather than a guard answering which
    precondition makes one more step safe.

    The loop is stepped once directly before `stop()` is ever called, so
    that the reproduction is not merely "a fresh loop" but one `stop()`
    itself is the first caller to ask anything of since scheduling its
    own `loop.stop` -- the actual precondition `stop_handle.cancel()`
    answers.
    """
    manager = a_manager()
    loop = manager.loop

    async def a_task() -> None:
        await asyncio.Event().wait()

    async def b_task() -> None:
        await asyncio.Event().wait()

    task_a = loop.create_task(a_task())
    task_b = loop.create_task(b_task())
    loop.run_until_complete(asyncio.sleep(0))
    assert not task_a.done()
    assert not task_b.done()

    manager.stop()


def test_stop_drains_a_task_whose_own_cancellation_needs_a_second_step(
    a_manager: AManagerFactory,
) -> None:
    """#377: `stop` drains a task whose own cancellation needs a second step.

    The unconditional drain below (`for task in pending: ...
    run_until_complete(task)`) is not, on its own, guarded against a task
    whose cancellation-unwind needs more than the one batch of
    already-ready callbacks the loop's very first `_run_once` since
    `stop()` scheduled its own `loop.stop` -- an `except CancelledError`
    handler that awaits a fresh, real timer rather than only re-awaiting
    an already-cancelled future. `stop_handle.cancel()` above is what
    answers it instead: cancelling that scheduled `loop.stop` outright,
    rather than guarding how many steps are taken before it, is what
    keeps it from firing mid-unwind regardless of how many steps this
    task's own cancellation needs.

    Neither #312's own regression test nor #368's (above in this file)
    builds a task shaped this way -- both use `asyncio.Event().wait()`,
    whose cancellation resolves inside that same first batch. This one
    does, on a manager whose thread was never started, where the drain
    loop would otherwise raise the identical `RuntimeError('Event loop
    stopped before Future completed.')`.
    """
    manager = a_manager()
    loop = manager.loop

    async def slow_unwind() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            raise

    task = loop.create_task(slow_unwind())
    loop.run_until_complete(asyncio.sleep(0))
    assert not task.done()

    manager.stop()


def test_stop_does_not_raise_where_start_was_called_but_run_never_reached_run_forever(
    a_manager: AManagerFactory,
) -> None:
    """#380: `stop` does not raise where `run` never reached `run_forever`.

    `self.ident is not None` is true from the moment `start()` is
    called, well before `run()` reaches `run_forever()`. Where `run()`
    returns before that -- a bind failure being the ordinary way -- the
    `loop.stop` `stop()` schedules at its own top is never delivered,
    and `self.ident is not None` reads `True` anyway: a grace step gated
    on it would run against a loop with nothing having ever stepped it,
    raising the identical `RuntimeError('Event loop stopped before
    Future completed.')` #368 is about. `stop_handle.cancel()` is what
    removes that failure outright, on this precondition as on every
    other this method can be handed, so nothing downstream of it needs a
    guard of its own to answer this scenario.

    A real bind failure, not a monkeypatched `_bind`, the same way
    `test_a_manager_that_cannot_bind_stops_being_alive` above gets one --
    with a real task created directly on `manager.loop` before `start()`,
    the same caller shape #368's own test above builds.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        # every interface: Windows lets `P2pManager`'s every-interface
        # bind succeed beside a socket that holds only loopback
        taken.bind(("", 0))
        taken.listen()
        manager = a_manager(port=taken.getsockname()[1])
        loop = manager.loop

        async def a_task() -> None:
            await asyncio.Event().wait()

        task = loop.create_task(a_task())
        loop.run_until_complete(asyncio.sleep(0))
        assert not task.done()

        manager.start()
        wait_until(lambda: not manager.is_alive())
        assert manager.ident is not None

        manager.stop()


def test_server_closes_a_connection_queued_in_the_instant_it_is_cancelled(
    a_manager: AManagerFactory,
) -> None:
    """#386: `server` closes a connection queued as its own task is cancelled.

    A connection can already sit in `server`'s own accept queue when
    something cancels the task waiting on it -- `Queue.get`'s own
    internal wakeup future can be discarded by `Task.cancel` exactly as
    `loop.sock_accept`'s own future can (#312), forcing `CancelledError`
    in on the task's next step rather than letting it resume with the
    result. What that discards is only the wakeup: the item itself lives
    in the queue's own deque and not inside that future, so it is still
    there for `server`'s own `finally` to close once the cancellation it
    raises unwinds through it -- unlike an accepted socket held by
    nothing but a discarded future, which goes out with the frame that
    unwinds and nothing else ever holding it.

    The two `call_soon` callbacks below are that instant, made deterministic:
    they run in the order they were scheduled, so the item has certainly landed
    by the time the cancel reaches the task.

    `listening_socket` is bound and put into `listen`, matching what
    `_bind` always hands `server` in production (#430): left merely
    constructed, `_accept_loop`'s own `sock_accept` fails on it
    synchronously and every retry races this test's own cancellation
    against Windows' Proactor allocating and abandoning its own internal
    accept socket, which is a real leak but not the one this test is for
    -- accepting nothing at all, bound and listening, is the ordinary
    idle shutdown `_accept_loop` is cancelled out of on every platform
    this node runs on, ceasing there without raising --
    `settimeout(0.0)` beside it for the same reason `_bind_one` carries
    its own: a blocking `accept()` reached synchronously, which is what
    a freshly constructed socket still is, freezes this single thread's
    event loop for the length of `pyproject.toml`'s own per-test ceiling
    rather than ever reaching `_accept_loop`'s `await`.
    """
    manager = a_manager()
    loop = manager.loop
    listening_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listening_socket.bind(("127.0.0.1", 0))
    listening_socket.listen()
    listening_socket.settimeout(0.0)
    accepted, theirs = socket.socketpair()

    task = loop.create_task(manager.server(loop, listening_socket))
    try:
        while listening_socket not in manager._accept_queues:
            loop.run_until_complete(asyncio.sleep(0))
        queue = manager._accept_queues[listening_socket]
        loop.call_soon(queue.put_nowait, (accepted, ("127.0.0.1", 18444)))
        loop.call_soon(task.cancel)
        with suppress(asyncio.CancelledError):
            loop.run_until_complete(task)
    finally:
        theirs.close()
        listening_socket.close()
    assert accepted.fileno() == -1


def test_accept_loop_discards_the_kernel_accepted_socket_on_the_documented_race(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 904: the cancel-after-`sock_accept` race raises, and is ignored.

    `_accept_loop`'s own docstring, and the comment above the `accepted`
    queue in `server`, describe a window `Task.cancel` cannot close:
    where the cancellation lands after `loop.sock_accept`'s internal
    future is already resolved with a real accepted socket, `Task.__wakeup`
    calls that future's own `result()` -- discarding the return value
    right there, before `_accept_loop`'s coroutine ever regains control --
    and then throws the `CancelledError` in regardless. Nothing this
    tree's code can reach ever holds that socket, so it is closed by its
    own `__del__`, raising `ResourceWarning: unclosed <socket.socket ...>`
    unraisably (btclib-org/btclib-node#904).

    `loop._run_once()` is what makes the race deterministic rather than
    timing-dependent: `BaseEventLoop._run_once`'s own `_process_events`
    call adds a ready reader's callback to `self._ready` *before* that
    same call snapshots `ntodo = len(self._ready)`, so one call both
    resolves `sock_accept`'s future (the reader callback's `sock.accept()`
    succeeding now that `client` has connected) and leaves the task's own
    wakeup queued rather than run -- exactly the gap between "the kernel
    resolved one `sock_accept`" and "`_accept_loop`'s own next step" the
    comment names. `task.cancel()` called in that gap cannot cancel the
    already-done future either, so it sets `Task._must_cancel` instead,
    which is what turns the wakeup already queued into a thrown
    `CancelledError` rather than a delivered result.

    That ordering is the **selector** loop's own: `BaseProactorEventLoop
    ._process_events` (`asyncio/proactor_events.py`, read on this tree's
    own `3.14`) is a no-op, `pass`, because a proactor loop resolves an
    overlapped operation's future earlier, inside `IocpProactor.select`
    itself (`asyncio/windows_events.py`) -- which schedules the task's
    wakeup through the same future-completion path *before* `_run_once`
    reads `self._ready` into `ntodo`, so that wakeup is one of the
    `ntodo` handles `_run_once` runs, not one left over for the next
    call. One `loop._run_once()` there does not leave the gap this
    docstring describes: it steps the accepting task all the way back
    into its next `sock_accept`, so `task.cancel()` below cancels that
    instead of discarding an already-resolved result -- a fresh,
    unaccepted connection, not a repeat of the discard #904 answers.
    `asyncio.new_event_loop()` (`P2pManager.__init__`) returns exactly
    such a proactor loop under Windows' own default policy, which is
    where this test would crash a worker instead of asserting
    (btclib-org/btclib-node#917): the two steps `race_once` expects in
    one `_run_once()` call happen in zero there, `task.cancel()` landing
    on live overlapped state this hand-driven sequencing does not reach.
    The native crash's cause is not measured beyond that; this skips the
    sequencing rather than tracking it down. `_accept_loop` itself is
    not implicated: its `sock_accept` retry on
    `BlockingIOError`/`InterruptedError` is already documented, in its
    own docstring, to cover both loop families.

    So the property below is asked of the loop actually in use, not of
    `sys.platform`: a platform is a proxy for which `_process_events`
    underlies `_run_once`, and asking the loop directly stays correct
    the day a policy or an interpreter changes it.
    """
    manager = a_manager()

    # No cell this suite's own coverage floor runs on ever takes this
    # branch: the gated job is `ubuntu-latest`, whose `asyncio.new_event_loop()`
    # is always a selector loop, so the skip below is exercised only on
    # the Windows job, which does not gate the floor.
    if not isinstance(  # pragma: no cover -- only a proactor loop takes this
        manager.loop, asyncio.selector_events.BaseSelectorEventLoop
    ):
        pytest.skip(
            "race_once() hand-drives a selector loop's own _run_once "
            "ordering (see this test's docstring); this loop is not one"
        )

    def race_once() -> None:
        loop = manager.loop
        listening_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listening_socket.bind(("127.0.0.1", 0))
        listening_socket.listen()
        listening_socket.settimeout(0.0)
        accepted: asyncio.Queue[
            tuple[socket.socket, tuple[str, int] | tuple[str, int, int, int]]
        ] = asyncio.Queue()
        task = loop.create_task(manager._accept_loop(listening_socket, accepted))
        # One step: `sock_accept` finds nothing pending yet, so it
        # registers a reader and suspends -- the state the race needs to
        # start from.
        loop.run_until_complete(asyncio.sleep(0))
        client = socket.create_connection(listening_socket.getsockname())
        try:
            # resolves the future; the wakeup is queued, not run. `_run_once`
            # is undocumented and unstubbed -- typeshed's `AbstractEventLoop`
            # and `BaseEventLoop` alike carry nothing named it.
            loop._run_once()  # type: ignore[attr-defined]
            task.cancel()  # lands in the gap: discards the result on the next step
            with suppress(asyncio.CancelledError):
                loop.run_until_complete(task)
        finally:
            client.close()
            listening_socket.close()
        assert accepted.empty()  # the accepted socket never reached the queue

    unraisable: list[BaseException | None] = []
    monkeypatch.setattr(
        sys, "unraisablehook", lambda ua: unraisable.append(ua.exc_value)
    )

    # Without an ignore entry naming this warning (#904),
    # `warnings.warn` itself raises inside the socket's own `__del__`,
    # and that raise is what reaches `sys.unraisablehook`.
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        race_once()
    assert len(unraisable) == 1
    assert isinstance(unraisable[0], ResourceWarning)
    assert str(unraisable[0]).startswith("unclosed <socket.socket")

    # Under this tree's own `pyproject.toml` `filterwarnings` -- active
    # here as it is for the whole suite -- the identical race raises
    # nothing at all: `warnings.warn` never turns the warning into an
    # exception, so `__del__` returns normally and `sys.unraisablehook`
    # is never called.
    unraisable.clear()
    race_once()
    assert not unraisable


def test_accept_loop_logs_and_retries_on_a_refused_accept(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_accept_loop`'s `OSError` arm logs and retries the accept.

    `accept()` can fail outright -- `ECONNABORTED` being the ordinary
    way, a peer resetting the connection between the kernel reporting
    it readable and the accept reaching it -- and this is what keeps
    that from ending the task outright: the queue `server` awaits is
    left untouched, and a fresh `sock_accept` is tried again rather than
    this coroutine returning.

    `sock_accept` itself is monkeypatched to fail rather than handed a
    socket engineered to make the real one fail: a duck-typed stand-in
    with a `fileno` of -1 reaches a selector loop's `sock.accept()` call
    harmlessly but reaches Windows' Proactor at the raw `AcceptEx`
    level, on the real fd it reads off that -1 rather than through any
    Python-level `.accept()` call -- which crashes the worker process
    outright rather than raising, on that platform only (#430). What
    this test is for is `_accept_loop`'s own retry-and-log arm, not the
    kernel's accept machinery underneath `sock_accept`, so a fake
    replacing `sock_accept` itself is the narrower fake and is what
    stays clear of it.

    The failure below is synchronous, so `loop.sock_accept`'s own
    internal future is already done the instant this loop's `await`
    reaches it -- awaiting an already-done future never suspends a task,
    so nothing but `_accept_loop`'s own `await asyncio.sleep(0)` lets the
    loop below step it more than once; without that yield this test hangs
    to `pyproject.toml`'s own per-test ceiling rather than reaching three
    attempts.
    """
    manager = a_manager()
    loop = manager.loop
    accepted: asyncio.Queue[Any] = asyncio.Queue()
    logged: list[Any] = []
    monkeypatch.setattr(manager.logger, "exception", lambda *a, **k: logged.append(a))

    async def refuse(
        sock: socket.socket,
    ) -> tuple[socket.socket, tuple[str, int]]:
        raise OSError("accept refused")  # noqa: TRY003

    monkeypatch.setattr(loop, "sock_accept", refuse)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
        task = loop.create_task(manager._accept_loop(server_socket, accepted))
        try:
            while len(logged) < 3:
                loop.run_until_complete(asyncio.sleep(0))
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                loop.run_until_complete(task)
    assert accepted.empty()


def test_accept_loop_out_of_descriptors_logs_each_failure_and_waits(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1961: an accept failing `EMFILE` is retried at a pace, not in a spin.

    While every accept fails, the attempts are few, and each is logged at
    info in Core's words, not as an exception with a traceback; once one
    succeeds, the connection is queued as any other.
    """
    manager = a_manager()
    loop = manager.loop
    accepted: asyncio.Queue[Any] = asyncio.Queue()
    informed: list[Any] = []
    failed: list[Any] = []
    monkeypatch.setattr(manager.logger, "info", lambda *a: informed.append(a))
    monkeypatch.setattr(manager.logger, "exception", lambda *a, **k: failed.append(a))
    ours, theirs = socket.socketpair()
    refusals: list[float] = []
    fail_until = time.monotonic() + 0.35
    backlog = [(ours, ("127.0.0.1", 45000))]

    async def out_of_descriptors(
        sock: socket.socket,
    ) -> tuple[socket.socket, tuple[str, int]]:
        if time.monotonic() < fail_until:
            refusals.append(time.monotonic())
            raise OSError(errno.EMFILE, "Too many open files")
        if backlog:
            return backlog.pop()
        # an empty backlog: the accept waits
        waiting: asyncio.Future[tuple[socket.socket, tuple[str, int]]] = (
            asyncio.get_running_loop().create_future()
        )
        return await waiting

    monkeypatch.setattr(loop, "sock_accept", out_of_descriptors)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
        task = loop.create_task(manager._accept_loop(server_socket, accepted))
        try:
            loop.run_until_complete(asyncio.wait_for(accepted.get(), 60))
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                loop.run_until_complete(task)
            theirs.close()
            ours.close()
    # a spin is refused at every pass of the loop in this window
    assert len(refusals) <= 6
    line = ("socket error accept failed: %s", f"Too many open files ({errno.EMFILE})")
    assert informed == [line] * len(refusals)
    assert not failed


def test_accept_loop_queues_an_address_accept_cannot_name_as_unset(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1981: no address from `accept` is warned over and queued `[::]:0`."""
    manager = a_manager()
    loop = manager.loop
    accepted: asyncio.Queue[Any] = asyncio.Queue()
    warned: list[Any] = []
    monkeypatch.setattr(manager.logger, "warning", lambda *a: warned.append(a))
    ours, theirs = socket.socketpair()
    backlog: list[tuple[socket.socket, None]] = [(ours, None)]

    async def no_address(sock: socket.socket) -> tuple[socket.socket, None]:
        if backlog:
            return backlog.pop()
        # an empty backlog: the accept waits
        waiting: asyncio.Future[tuple[socket.socket, None]] = (
            asyncio.get_running_loop().create_future()
        )
        return await waiting

    monkeypatch.setattr(loop, "sock_accept", no_address)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_socket:
        task = loop.create_task(manager._accept_loop(server_socket, accepted))
        try:
            queued = loop.run_until_complete(asyncio.wait_for(accepted.get(), 60))
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                loop.run_until_complete(task)
            theirs.close()
            ours.close()
    assert queued == (ours, ("::", 0))
    assert warned == [("Unknown socket family",)]


def test_server_takes_a_peer_at_the_unset_address(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1981: a peer queued at `[::]:0` is a pending connection."""
    manager = a_manager(port=get_random_port())
    manager.start()
    wait_until_listening(manager)
    try:
        _, theirs = land_an_inbound_peer(manager, "::", 0)
        with closing(theirs):
            wait_until(lambda: manager.pending_connections)
            (conn,) = manager.pending_connections.values()
            assert conn.inbound
            assert conn.address.network_id == BIP155Network.IPV6
            assert conn.address.address == bytes(16)
            assert conn.address.port == 0
    finally:
        manager.stop()
        manager.join(timeout=10)


def test_an_ipv6_peer_reset_before_the_accept_leaves_the_listener_up(  # pragma: no cover -- the body needs IPv6
    a_manager: AManagerFactory,
) -> None:
    """ISS 1981: after peers that reset before the accept, the next is taken.

    On macOS `accept` answers no address for such an IPv6 peer, at least
    some of the time, depending on whether the reset beats the accept.
    """
    port = get_random_port()
    manager = a_running_manager(a_manager, port)
    wait_until_listening(manager)
    try:
        try:
            socket.create_connection(("::1", port), timeout=20).close()
        except OSError as refused:
            pytest.skip(f"this host has no IPv6: {refused}")
        for _ in range(3):
            resetting = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            resetting.connect(("::1", port))
            resetting.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            resetting.close()
            time.sleep(0.2)
        with socket.create_connection(("::1", port), timeout=20) as peer:
            ours = peer.getsockname()[1]
            wait_until(
                lambda: any(
                    conn.address.port == ours
                    for conn in list(manager.pending_connections.values())
                )
            )
    finally:
        manager.stop()
        manager.join(timeout=10)


# Run in a subprocess, since it lowers `RLIMIT_NOFILE` for the process: a
# listener with connections queued, every descriptor taken, then two
# freed 0.35 seconds in and one more client connected. It prints the
# accepts tried, the lines logged and whether a connection was accepted.
_EXHAUST_DESCRIPTORS = """
import asyncio, json, os, resource, socket, time
from types import SimpleNamespace
from btclib_node.p2p.manager import P2pManager

logged = []
logger = SimpleNamespace(
    info=lambda *a: logged.append(a[0] % a[1:]),
    exception=lambda *a, **k: logged.append("exception"),
)
attempts = 0


async def main():
    loop = asyncio.get_running_loop()
    real = loop.sock_accept

    async def counted(sock):
        global attempts
        attempts += 1
        return await real(sock)

    loop.sock_accept = counted
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    clients = [socket.create_connection(listener.getsockname()) for _ in range(3)]
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    held = []
    try:
        while True:
            held.append(os.open(os.devnull, os.O_RDONLY))
    except OSError:
        pass
    queue = asyncio.Queue()
    task = loop.create_task(
        P2pManager._accept_loop(SimpleNamespace(logger=logger), listener, queue)
    )
    await asyncio.sleep(0.35)
    os.close(held.pop())
    os.close(held.pop())
    clients.append(socket.create_connection(listener.getsockname()))
    try:
        await asyncio.wait_for(queue.get(), 10)
        got = True
    except TimeoutError:
        got = False
    task.cancel()
    print(json.dumps({"attempts": attempts, "logged": logged, "accepted": got}))


asyncio.run(main())
"""


@pytest.mark.skipif(sys.platform == "win32", reason="`resource` is POSIX only")
def test_accept_loop_survives_the_kernel_running_out_of_descriptors() -> None:
    """ISS 1961: a real `EMFILE`, from a lowered `RLIMIT_NOFILE`, is not a spin.

    Where the kernel keeps the connection queued, each accept fails at
    once; macOS drops it, so the loop there fails once per queued
    connection. On either, the loop tries a few times, logs each, and
    accepts once a descriptor is free.
    """
    run = subprocess.run(  # noqa: S603 -- this interpreter, a script above
        [sys.executable, "-c", _EXHAUST_DESCRIPTORS],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    report = json.loads(run.stdout)
    assert report["accepted"]
    # a spin tries an accept at every pass of the loop in this window
    assert report["attempts"] <= 8
    refused = f"socket error accept failed: Too many open files ({errno.EMFILE})"
    assert report["logged"]
    assert set(report["logged"]) == {refused}


def test_report_server_failure_logs_a_real_exception(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_report_server_failure` logs whatever `server`'s own task raised.

    `run`'s own `.add_done_callback` is what reaches this, not a live
    listener -- a `future` neither cancelled nor holding a
    `CancelledError`, the two arms the tests beside this one cover.
    """
    manager = a_manager()
    logged: list[BaseException | None] = []
    monkeypatch.setattr(
        manager.logger,
        "error",
        lambda *a, exc_info=None, **k: logged.append(exc_info),
        raising=False,
    )
    future: Future[None] = Future()
    boom = ValueError("boom")
    future.set_exception(boom)
    manager._report_server_failure(future)
    assert logged == [boom]


def test_report_server_failure_suppresses_a_cancelled_future(
    a_manager: AManagerFactory,
) -> None:
    """`_report_server_failure` does not raise where `future.cancelled()`.

    This is the ordinary shape `stop`'s own sweep leaves behind: cancelling
    the `asyncio.Task` underneath `future` puts `future` itself into the
    cancelled state through `run_coroutine_threadsafe`'s own chaining
    (`asyncio.futures._set_concurrent_future_state`), and
    `future.exception()` on a cancelled future raises rather than
    returning -- which is what the `with suppress` this method opens
    with answers, before the `isinstance` arm below it is ever reached.
    """
    manager = a_manager()
    future: Future[None] = Future()
    assert future.cancel()
    manager._report_server_failure(future)


def test_report_server_failure_does_not_log_a_returned_cancelled_error(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_report_server_failure`'s `isinstance` arm, `stop` never reaches.

    `future.cancelled()` being true is what the test above covers. A
    `server` task that ends on a `CancelledError` is cancelled, whether
    `Task.cancel` threw it in or the coroutine raised one of its own,
    and `run_coroutine_threadsafe` cancels `future` with it, so this arm
    has no path through this class's ordinary use. This test reaches it
    with a `Future` given an `asyncio.CancelledError` through
    `set_exception`. Kept and reached here, on the same reasoning the
    coverage floor argues for a safety branch generally.
    """
    manager = a_manager()
    logged: list[BaseException | None] = []
    monkeypatch.setattr(
        manager.logger,
        "error",
        lambda *a, exc_info=None, **k: logged.append(exc_info),
        raising=False,
    )
    future: Future[None] = Future()
    future.set_exception(asyncio.CancelledError())
    manager._report_server_failure(future)
    assert not logged


FULL_NODE = ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_WITNESS


def a_feeler_manager(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    new: NetworkAddressV2 | None,
    conns: Sequence[Any] = (),
    **attributes: Any,
) -> tuple[P2pManager, list[dict[str, Any]]]:
    """Build a manager whose next dial is a feeler to `new`, recording it.

    Both targets are met by `conns`, or by eight and two peers where none
    are given, and the feeler timer is due. The draw without `new_only`
    refuses to be asked: a feeler draws from the new table alone.
    """
    ours, theirs = socket.socketpair()
    ours.close()
    theirs.close()

    async def answers(address: NetworkAddressV2) -> socket.socket:
        return ours

    made: list[dict[str, Any]] = []
    monkeypatch.setattr(manager_module, "dial", answers)
    monkeypatch.setattr(manager_module, "_FEELER_SLEEP_WINDOW", 0)
    peer_db = a_peer_db_stub(
        is_empty=False, random_new_address=lambda: new, **attributes
    )
    manager = a_manager(peer_db=peer_db)
    for conn in conns or automatic_conns(8, 2):
        conn.address = conn.address if conns else peer_address(f"10.{conn.id}.0.1", 1)
        manager.connections[conn.id] = conn
    manager._next_feeler = 0
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kwargs: made.append(kwargs)
    )
    return manager, made


def test_a_feeler_is_dialled_once_both_targets_are_met(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1096: `ConnectionType::FEELER`, off the new table, on its timer.

    Picking it draws the timer again, so a second pass dials nothing.
    """
    # a draw as short as the test takes would make the second pass dial
    monkeypatch.setattr(manager_module, "_exponential_delay", lambda _: 1000.0)
    new = peer_address("5.6.7.8", 18444, services=FULL_NODE)
    manager, made = a_feeler_manager(a_manager, monkeypatch, new)
    asyncio.run(manager._maybe_dial_more_peers())
    assert made == [
        {
            "inbound": False,
            "automatic": True,
            "block_relay": False,
            "feeler": True,
            "use_v2transport": False,
        }
    ]
    # redrawn from the 0 the fixture sets
    assert manager._next_feeler > 0
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(made) == 1


@pytest.mark.parametrize(
    ("services", "dials"),
    [
        (FULL_NODE, True),
        (ServiceFlags.NODE_NETWORK_LIMITED, True),
        (ServiceFlags.NODE_WITNESS, False),
        (0, False),
    ],
)
def test_a_feeler_wants_only_an_address_db(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    services: int,
    *,
    dials: bool,
) -> None:
    """Core's `MayHaveUsefulAddressDB`, not `HasAllDesirableServiceFlags`."""
    new = peer_address("5.6.7.8", 18444, services=services)
    manager, made = a_feeler_manager(a_manager, monkeypatch, new)
    asyncio.run(manager._maybe_dial_more_peers())
    assert bool(made) is dials


def test_a_feeler_draws_again_past_an_address_with_no_address_db(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `continue` on `MayHaveUsefulAddressDB`, inside the 100 tries.

    The first draw fails it and the second is dialled, in the same pass;
    a pass whose every draw fails it stops at `_MAX_DRAWS_PER_PASS`.
    """
    useless = peer_address("5.6.7.8", 18444, services=ServiceFlags.NODE_WITNESS)
    useful = peer_address("9.9.9.9", 18444, services=FULL_NODE)
    draws = iter([useless, useful])
    manager, _ = a_feeler_manager(a_manager, monkeypatch, None)
    manager.peer_db = a_peer_db_stub(
        is_empty=False, random_new_address=lambda: next(draws)
    )
    dialled: list[NetworkAddressV2] = []

    async def dial(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", dial)
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled == [useful]
    counted: list[NetworkAddressV2] = []

    def count() -> NetworkAddressV2:
        counted.append(useless)
        return useless

    manager.peer_db = a_peer_db_stub(is_empty=False, random_new_address=count)
    manager._next_feeler = 0
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(counted) == manager_module._MAX_DRAWS_PER_PASS
    assert dialled == [useful]


def test_a_feeler_is_held_to_no_network_group(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `!fFeeler &&` ahead of its network-group refusal."""
    conns = automatic_conns(8, 2)
    for conn in conns:
        conn.address = peer_address(f"5.6.{conn.id}.1", 1)
    new = peer_address("5.6.7.8", 18444, services=FULL_NODE)
    manager, made = a_feeler_manager(a_manager, monkeypatch, new, conns)
    asyncio.run(manager._maybe_dial_more_peers())
    assert made


@pytest.mark.parametrize("discouraged", [False, True])
def test_a_feeler_waits_a_uniform_second_before_its_dial(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, *, discouraged: bool
) -> None:
    """Core's `FEELER_SLEEP_WINDOW`: up to a second, drawn ahead of the dial.

    Ahead of `OpenNetworkConnection`'s refusals too, which Core asks once
    the wait is over: a discouraged address is refused after it.
    """
    window = manager_module._FEELER_SLEEP_WINDOW
    new = peer_address("5.6.7.8", 18444, services=FULL_NODE)
    manager, _ = a_feeler_manager(a_manager, monkeypatch, new)
    monkeypatch.setattr(manager_module, "_FEELER_SLEEP_WINDOW", window)
    events: list[object] = []

    class Draws:
        def uniform(self, low: float, high: float) -> float:
            events.append((low, high))
            return 0.0

        def expovariate(self, rate: float) -> float:
            return 1 / rate

    async def dial(address: NetworkAddressV2) -> None:
        events.append(address)

    def is_discouraged(address: NetworkAddressV2) -> bool:
        events.append("asked")
        return discouraged

    monkeypatch.setattr(secrets, "SystemRandom", Draws)
    monkeypatch.setattr(manager_module, "dial", dial)
    monkeypatch.setattr(manager, "is_discouraged", is_discouraged)
    asyncio.run(manager._maybe_dial_more_peers())
    assert events == [(0, 1.0), "asked", *([] if discouraged else [new])]


def test_a_feeler_to_nothing_new_dials_nothing(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty new table is Core's invalid address: the pass ends."""
    manager, made = a_feeler_manager(a_manager, monkeypatch, None)
    asyncio.run(manager._maybe_dial_more_peers())
    assert not made


def test_a_feeler_waits_behind_both_targets_and_the_extra_peer(
    a_manager: AManagerFactory,
) -> None:
    """`ThreadOpenConnections`' order: a feeler comes after the other three."""
    manager = a_manager()
    manager._next_feeler = 0
    manager.start_extra_block_relay_peers = True
    manager._next_extra_block_relay = 0
    outbound = manager_module._Outbound
    assert manager._next_outbound(7, 2) is outbound.FULL_RELAY
    assert manager._next_outbound(8, 1) is outbound.BLOCK_RELAY
    assert manager._next_outbound(8, 2) is outbound.BLOCK_RELAY
    assert manager._next_outbound(8, 2) is outbound.FEELER
    assert manager._next_outbound(8, 2) is None


def test_a_feeler_counts_against_the_grants_and_no_target(
    a_manager: AManagerFactory,
) -> None:
    """A feeler holds a `semOutbound` grant, and is no full-relay peer.

    Seven full-relay peers and a feeler leave the full-relay target
    unmet; eight, two and a feeler take every grant at the default.
    """
    drawn: list[None] = []
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn.append(None))
    feeler = a_conn(20, automatic=True, feeler=True)
    manager = a_manager([*automatic_conns(7, 2), feeler], peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert drawn
    drawn.clear()
    manager = a_manager([*automatic_conns(8, 2), feeler], peer_db=peer_db)
    manager._next_feeler = 0
    manager.start_extra_block_relay_peers = True
    manager._next_extra_block_relay = 0
    asyncio.run(manager._maybe_dial_more_peers())
    assert not drawn


def test_a_feeler_leaves_its_network_group_to_other_peers(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `case ConnectionType::FEELER: break`: a feeler adds no group."""
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    drawn = a_full_node("5.6.7.8", 18444)
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn)
    feeler = a_conn(
        1, automatic=True, feeler=True, address=peer_address("5.6.1.1", 18444)
    )
    manager = a_manager([feeler], peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled == [drawn]


def test_an_addr_fetch_connection_leaves_its_network_group_to_other_peers(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`IsOutboundOrBlockRelayConn` answers `false` for `ADDR_FETCH` too.

    Mirrors the feeler test above: an addr-fetch connection in the same
    network group as the draw does not hold that group against it.
    """
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    drawn = a_full_node("5.6.7.8", 18444)
    peer_db = a_peer_db_stub(is_empty=False, random_address=lambda: drawn)
    fetching = a_conn(1, addr_fetch=True, address=peer_address("5.6.1.1", 18444))
    manager = a_manager([fetching], peer_db=peer_db)
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled == [drawn]


def test_the_feeler_timer_is_drawn_as_the_manager_runs(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run` draws Core's `next_feeler` off its own start, `FEELER_INTERVAL`."""
    monkeypatch.setattr(manager_module, "_exponential_delay", lambda mean: mean)
    manager = a_manager(listen=False, max_connections=0)
    assert manager._next_feeler == math.inf
    before = time.time()
    manager.start()
    wait_until(manager.loop.is_running)
    assert before + 120 <= manager._next_feeler <= time.time() + 120


def test_create_connection_marks_a_feeler(a_manager: AManagerFactory) -> None:
    """ISS 1096: the kind is on the connection before its task first runs."""
    manager = a_manager()
    ours, theirs = socket.socketpair()
    address = peer_address("1.2.3.4", 18444)

    async def create() -> None:
        manager.create_connection(
            ours, address, inbound=False, automatic=True, feeler=True
        )
        (conn,) = manager.pending_connections.values()
        assert conn.feeler
        assert not conn.block_relay
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)

    with ours, theirs:
        manager.loop.run_until_complete(create())


ANCHOR = peer_address("5.6.7.8", 18444, services=FULL_NODE)


def test_an_anchor_comes_first_while_the_block_relay_only_target_is_unmet(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1097: Core's `anchor` arm, ahead of the full-relay target."""
    manager = a_manager()
    outbound = manager_module._Outbound
    manager.anchors = [ANCHOR]
    assert manager._next_outbound(0, 1) is outbound.ANCHOR
    assert manager._next_outbound(0, 2) is outbound.FULL_RELAY
    manager.anchors = []
    assert manager._next_outbound(8, 1) is outbound.BLOCK_RELAY


@pytest.mark.parametrize(
    "refused",
    [
        peer_address("5.6.7.9", 18444, services=ServiceFlags.NODE_NETWORK),
        peer_address("7.7.1.1", 18444, services=FULL_NODE),
        NetworkAddressV2(0, FULL_NODE, BIP155Network.TORV3, bytes(32), 8333),
        peer_address("0.0.0.0", 18444, services=FULL_NODE),  # noqa: S104
        peer_address("255.255.255.255", 18444, services=FULL_NODE),
        peer_address("::", 18444, services=FULL_NODE),
        peer_address("2001:db8::1", 18444, services=FULL_NODE),
    ],
    ids=[
        "services",
        "network-group",
        "undialable",
        "unspecified",
        "broadcast",
        "unspecified-ipv6",
        "documentation",
    ],
)
def test_an_anchor_is_popped_off_the_back_past_those_refused(
    a_manager: AManagerFactory, refused: NetworkAddressV2
) -> None:
    """Core's anchor loop: the back first, each refusal dropped for good.

    Short of `HasAllDesirableServiceFlags`, in a network group an outbound
    peer holds, on a network this node cannot dial, or refused by
    `CNetAddr::IsValid`: the unspecified and broadcast addresses and
    RFC3849's documentation range.
    """
    manager = a_manager()
    manager.anchors = [ANCHOR, refused]
    assert manager._pop_anchor({net_group(peer_address("7.7.2.2", 1))}) == ANCHOR
    assert not manager.anchors


@pytest.mark.parametrize("port", [8333, 18444])
def test_an_anchor_that_is_this_node_s_own_is_passed_over(
    a_manager: AManagerFactory, port: int
) -> None:
    """ISS 1238: Core's anchor loop refuses `IsLocal(addr)` too.

    `IsLocal` compares the host alone, so an anchor at this node's own
    host on another port is refused the same way as any other.
    """
    manager = a_manager()
    own = peer_address("9.9.9.9", port, services=FULL_NODE)
    manager.local_addresses = frozenset({host_key(peer_address("9.9.9.9", 1))})
    manager.anchors = [ANCHOR, own]
    assert manager._pop_anchor({net_group(peer_address("7.7.2.2", 1))}) == ANCHOR
    assert not manager.anchors


def test_an_anchor_short_of_any_left_draws_from_the_table(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's loop goes on to `addrman` with the anchors spent.

    The dial is still block-relay-only, and the refused anchor is gone.
    """
    drawn = a_full_node("9.9.9.9", 18444)
    manager = a_manager(peer_db=a_peer_db_stub(random_address=lambda: drawn))
    refused = peer_address("5.6.7.9", 18444)
    manager.anchors = [refused]
    made: list[tuple[NetworkAddressV2, dict[str, Any]]] = []

    async def answers(address: NetworkAddressV2) -> bool:
        return True

    monkeypatch.setattr(manager_module, "dial", answers)
    monkeypatch.setattr(
        manager,
        "create_connection",
        lambda sock, address, **kwargs: made.append((address, kwargs)),
    )
    asyncio.run(
        manager._dial_one_draw(
            set(), set(), manager_module._Outbound.ANCHOR, count_failures=False
        )
    )
    assert made == [
        (
            drawn,
            {
                "inbound": False,
                "automatic": True,
                "block_relay": True,
                "feeler": False,
                "use_v2transport": False,
            },
        )
    ]
    assert not manager.anchors


def test_an_anchor_is_dialled_block_relay_only_with_the_table_empty(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core tries its anchors ahead of `addrman`, whatever that holds."""
    ours, theirs = socket.socketpair()
    ours.close()
    theirs.close()

    async def answers(address: NetworkAddressV2) -> socket.socket:
        return ours

    made: list[tuple[NetworkAddressV2, dict[str, Any]]] = []
    monkeypatch.setattr(manager_module, "dial", answers)
    manager = a_manager()
    manager.anchors = [ANCHOR]
    monkeypatch.setattr(
        manager,
        "create_connection",
        lambda sock, address, **kwargs: made.append((address, kwargs)),
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert made == [
        (
            ANCHOR,
            {
                "inbound": False,
                "automatic": True,
                "block_relay": True,
                "feeler": False,
                "use_v2transport": False,
            },
        )
    ]


def test_an_anchor_dial_records_its_try(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `ConnectNode` calls `Attempt` for an anchor's dial too.

    Recorded whether or not the connect answered, as for any other dial.
    """

    async def refuses(address: NetworkAddressV2) -> None:
        return None

    monkeypatch.setattr(manager_module, "dial", refuses)
    manager = a_manager(peer_db=a_peer_db_stub())
    manager.anchors = [ANCHOR]
    asyncio.run(
        manager._dial_one_draw(
            set(), set(), manager_module._Outbound.ANCHOR, count_failures=False
        )
    )
    assert list(tries_of(manager)) == [endpoint_key(ANCHOR)]


def an_anchors_file(manager: P2pManager, anchors: list[NetworkAddressV2]) -> Path:
    """Write `anchors` where `manager` reads them, and return the path."""
    path = manager._anchors_path
    dump_anchors(path, RegTest().magic, anchors)
    return path


@pytest.mark.parametrize("connect", [(), ("1.2.3.4:18444",)])
def test_the_anchors_are_read_as_the_manager_runs_and_the_file_goes(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    connect: Sequence[str],
) -> None:
    """`CConnman::Start` reads two at most, and none under `-connect`.

    The read logs `ReadAnchors`' line, of the three the file holds.
    """
    anchors = [peer_address(f"5.6.{i}.1", 18444, services=FULL_NODE) for i in range(3)]
    manager = a_manager(listen=False, max_connections=0, connect=connect)
    logged: list[str] = []
    monkeypatch.setattr(
        manager,
        "logger",
        SimpleNamespace(
            info=lambda fmt, *args: logged.append(fmt % args),
            log_debug=lambda *a: None,
            exception=lambda *a: None,
        ),
    )
    path = an_anchors_file(manager, anchors)
    manager.start()
    wait_until(manager.loop.is_running)
    assert manager.anchors == ([] if connect else anchors[:2])
    assert path.exists() is bool(connect)
    loaded = 'Loaded 3 addresses from "anchors.dat"'
    assert (loaded in logged) is not bool(connect)


def test_the_block_relay_only_peers_are_the_anchors_written_at_stop(
    a_manager: AManagerFactory,
) -> None:
    """`StopNodes`: the first two opened, pending ones included, as dialled."""
    conns = [
        a_conn(3, block_relay=True, address=peer_address("5.6.3.1", 1)),
        a_conn(1, address=peer_address("5.6.1.1", 1)),
        a_conn(2, block_relay=True, address=peer_address("5.6.2.1", 1)),
        a_conn(4, block_relay=True, address=peer_address("5.6.4.1", 1)),
    ]
    manager = a_manager(conns[:2], listen=False, max_connections=0)
    for conn in conns[2:]:
        manager.pending_connections[conn.id] = conn
    manager.start()
    wait_until(manager.loop.is_running)
    manager.stop()
    path = manager._anchors_path
    assert read_anchors(path, RegTest().magic) == [
        conns[2].address,
        conns[0].address,
    ]
    # once, as `StopNodes` clears `fAddressesInitialized` as it dumps
    manager._dump_anchors()
    assert not path.exists()


def three_block_relay_conns() -> list[Any]:
    """Block-relay-only peers opened in id order, one more than anchors hold."""
    return [
        a_conn(i, block_relay=True, address=peer_address(f"5.6.{i}.1", 1))
        for i in (1, 2, 3)
    ]


def test_the_block_relay_only_peers_are_written_at_stop_with_the_network_off(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1753, bitcoin/bitcoin#34213: the peers held when it went off."""
    conns = three_block_relay_conns()
    manager = a_manager(conns, listen=False, max_connections=0)
    manager.start()
    wait_until(manager.loop.is_running)
    manager.set_network_active(active=False)
    manager.connections.clear()
    manager.stop()
    assert read_anchors(manager._anchors_path, RegTest().magic) == [
        conns[0].address,
        conns[1].address,
    ]


def test_anchors_held_are_kept_when_the_network_goes_off_with_no_peer(
    a_manager: AManagerFactory,
) -> None:
    """Core keeps `m_anchors` where `GetCurrentBlockRelayOnlyConns` is empty."""
    manager = a_manager([a_conn(1)], listen=False, max_connections=0)
    manager.start()
    wait_until(manager.loop.is_running)
    manager.anchors = [ANCHOR]
    manager.set_network_active(active=False)
    assert manager.anchors == [ANCHOR]
    manager.stop()
    assert read_anchors(manager._anchors_path, RegTest().magic) == [ANCHOR]


def test_stored_anchors_give_way_to_the_peers_held_when_the_network_goes_off(
    a_manager: AManagerFactory,
) -> None:
    """Core's `m_anchors = std::move(anchors)`, over what was stored."""
    conn = a_conn(1, block_relay=True, address=peer_address("5.6.1.1", 1))
    manager = a_manager([conn], listen=False, max_connections=0)
    manager.anchors = [ANCHOR]
    manager.set_network_active(active=False)
    assert manager.anchors == [conn.address]


def test_the_peers_held_are_written_at_stop_when_the_network_is_off_with_no_anchor(
    a_manager: AManagerFactory,
) -> None:
    """`StopNodes` writes `m_anchors` only where it is not empty."""
    conn = a_conn(1, block_relay=True, address=peer_address("5.6.1.1", 1))
    manager = a_manager([conn], listen=False, max_connections=0)
    manager.start()
    wait_until(manager.loop.is_running)
    manager.network_active = False
    manager.stop()
    assert read_anchors(manager._anchors_path, RegTest().magic) == [conn.address]


def test_an_anchor_is_not_chosen_while_the_network_is_off(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1753: `_next_outbound` keeps it for the day the network is on."""
    manager = a_manager()
    outbound = manager_module._Outbound
    manager.anchors = [ANCHOR]
    manager.set_network_active(active=False)
    assert manager._next_outbound(0, 1) is outbound.FULL_RELAY
    assert manager.anchors == [ANCHOR]
    manager.set_network_active(active=True)
    assert manager._next_outbound(0, 1) is outbound.ANCHOR


@pytest.mark.parametrize("active", [True, False])
def test_the_anchors_are_announced_only_with_the_network_on(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    active: bool,
) -> None:
    """Core logs `anchors will be tried` under `fNetworkActive` alone."""
    manager = a_manager(listen=False, max_connections=0)
    manager.network_active = active
    logged: list[str] = []
    monkeypatch.setattr(
        manager,
        "logger",
        SimpleNamespace(
            info=lambda fmt, *args: logged.append(fmt % args),
            log_debug=lambda *a: None,
            exception=lambda *a: None,
        ),
    )
    an_anchors_file(manager, [ANCHOR])
    manager.start()
    wait_until(manager.loop.is_running)
    announced = "1 block-relay-only anchors will be tried for connections."
    assert (announced in logged) is active
    assert manager.anchors == [ANCHOR]


@pytest.mark.parametrize("started", [True, False])
def test_no_anchor_is_written_under_connect_or_short_of_the_start(
    a_manager: AManagerFactory, *, started: bool
) -> None:
    """`fAddressesInitialized` and `m_use_addrman_outgoing` both guard it."""
    conn = a_conn(1, block_relay=True, address=peer_address("5.6.1.1", 1))
    connect = ("1.2.3.4:18444",) if started else ()
    manager = a_manager([conn], listen=False, max_connections=0, connect=connect)
    if started:
        manager.start()
        wait_until(manager.loop.is_running)
    manager.stop()
    assert not manager._anchors_path.exists()


def test_an_anchors_file_that_cannot_be_written_is_logged(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`SerializeFileDB` logs its failure, and the stop goes on."""
    logged: list[object] = []
    manager = a_manager(listen=False, max_connections=0)
    monkeypatch.setattr(
        manager,
        "logger",
        SimpleNamespace(
            info=lambda *a: None,
            log_debug=lambda *a: None,
            exception=lambda *a: logged.append(a),
        ),
    )

    def fails(*args: object) -> NoReturn:
        raise OSError

    monkeypatch.setattr(manager_module, "dump_anchors", fails)
    manager.start()
    wait_until(manager.loop.is_running)
    manager.stop()
    assert logged == [("Failed to write %s", "anchors.dat")]


def test_a_stale_tip_opens_one_full_relay_peer_past_the_target(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1100: `GetTryNewOutboundPeer()`, past both targets, then the rest."""
    manager = a_manager()
    outbound = manager_module._Outbound
    manager.try_new_outbound_peer = True
    manager._next_feeler = 0
    manager.start_extra_block_relay_peers = True
    manager._next_extra_block_relay = 0
    assert manager._next_outbound(8, 1) is outbound.BLOCK_RELAY
    assert manager._next_outbound(8, 2) is outbound.FULL_RELAY
    assert manager._next_outbound(9, 2) is outbound.FULL_RELAY
    manager.try_new_outbound_peer = False
    assert manager._next_outbound(9, 2) is outbound.BLOCK_RELAY


def a_network_manager(
    a_manager: AManagerFactory,
    conns: Sequence[Any],
    on: dict[Network, NetworkAddressV2],
    max_connections: int = DEFAULT_MAX_PEER_CONNECTIONS,
) -> P2pManager:
    """Build a manager whose table holds `on`, one address per network.

    `address_sampler` draws `on`'s address for the network it is given,
    and refuses to be asked for none.
    """

    def address_sampler(
        *, new_only: bool = False, network: Network | None = None
    ) -> Callable[[], NetworkAddressV2 | None]:
        assert network is not None
        assert not new_only
        return lambda: on.get(network)

    peer_db = a_peer_db_stub(
        is_empty=False,
        holds_network=lambda network_id: any(
            address.network_id == network_id for address in on.values()
        ),
        address_sampler=address_sampler,
    )
    manager = a_manager(conns, peer_db=peer_db, max_connections=max_connections)
    manager._next_extra_network_peer = 0
    return manager


V6 = a_full_node("2a00::1", 18444)


@pytest.mark.parametrize(
    ("full_relay", "max_connections", "dials"),
    [(8, DEFAULT_MAX_PEER_CONNECTIONS, True), (9, DEFAULT_MAX_PEER_CONNECTIONS, False)],
)
def test_an_extra_peer_is_dialled_for_a_network_no_peer_is_on(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    full_relay: int,
    max_connections: int,
    *,
    dials: bool,
) -> None:
    """ISS 1100: Core's `MaybePickPreferredNetwork`, at exactly eight peers.

    The eight are on IPv4 and the table holds IPv6: the timer is drawn
    again where the network is picked, and the dial is a full-relay one
    to the IPv6 address.
    """
    conns = [
        a_conn(i, automatic=True, address=peer_address(f"5.{i}.0.1", 1))
        for i in range(full_relay)
    ]
    manager = a_network_manager(a_manager, conns, {Network.IPV6: V6}, max_connections)
    expected = manager_module._Outbound.NETWORK if dials else None
    assert manager._next_outbound(full_relay, 2) is expected
    # redrawn from the 0 the fixture sets, where it dials; a draw can be
    # shorter than the test's own clock read
    assert (manager._next_extra_network_peer > 0) is dials
    if dials:
        assert network_dials(manager, monkeypatch, set()) == [(V6, FULL_RELAY)]


FULL_RELAY = {
    "inbound": False,
    "automatic": True,
    "block_relay": False,
    "feeler": False,
    "use_v2transport": False,
}


def network_dials(
    manager: P2pManager, monkeypatch: pytest.MonkeyPatch, groups: set[bytes]
) -> list[tuple[NetworkAddressV2, dict[str, Any]]]:
    """Run one `NETWORK` pass of `_dial_one_draw`, answering what it made."""
    made: list[tuple[NetworkAddressV2, dict[str, Any]]] = []

    async def answers(address: NetworkAddressV2) -> bool:
        return True

    monkeypatch.setattr(manager_module, "dial", answers)
    monkeypatch.setattr(
        manager,
        "create_connection",
        lambda sock, address, **kwargs: made.append((address, kwargs)),
    )
    asyncio.run(
        manager._dial_one_draw(
            set(), groups, manager_module._Outbound.NETWORK, count_failures=False
        )
    )
    return made


def test_an_extra_network_peer_draws_again_past_a_held_group(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1100: the `preferred_net` draw runs in Core's loop of 100 tries.

    A draw in a group an outbound peer holds is followed by another, on
    the same network.
    """
    held = a_full_node("2a01::1", 18444)
    draws = iter([held, V6])
    manager = a_network_manager(a_manager, [], {})
    monkeypatch.setattr(
        manager.peer_db,
        "address_sampler",
        lambda *, new_only, network: (
            lambda: next(draws) if network is Network.IPV6 else None
        ),
    )
    manager._preferred_network = Network.IPV6
    made = network_dials(manager, monkeypatch, {net_group(held)})
    assert made == [(V6, FULL_RELAY)]


def test_an_extra_network_peer_is_held_to_the_loop_s_other_skips(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1100: the `preferred_net` draw is passed over as any other is.

    Short of `HasAllDesirableServiceFlags`, one of the skips past the
    network-group one, it is followed by another draw on the same network.
    """
    short = peer_address("2a01::1", 18444, services=ServiceFlags.NODE_NETWORK)
    draws = iter([short, V6])
    manager = a_network_manager(a_manager, [], {})
    monkeypatch.setattr(
        manager.peer_db,
        "address_sampler",
        lambda *, new_only, network: (
            lambda: next(draws) if network is Network.IPV6 else None
        ),
    )
    manager._preferred_network = Network.IPV6
    assert network_dials(manager, monkeypatch, set()) == [(V6, FULL_RELAY)]


def test_no_extra_network_peer_below_core_s_eight_full_relay_peers(
    a_manager: AManagerFactory,
) -> None:
    """`m_max_outbound_full_relay == MAX_OUTBOUND_FULL_RELAY_CONNECTIONS`.

    At `-maxconnections=7` seven full-relay peers meet the target, and no
    network peer is added to them.
    """
    manager = a_network_manager(a_manager, [], {Network.IPV6: V6}, 7)
    assert manager.max_outbound_full_relay == 7
    assert manager._next_outbound(7, 0) is None


@pytest.mark.parametrize(
    "on", [{}, {Network.IPV4: peer_address("5.9.0.1", 1)}], ids=["empty", "held"]
)
def test_no_network_to_prefer_draws_no_timer(
    a_manager: AManagerFactory, on: dict[Network, NetworkAddressV2]
) -> None:
    """A network with a peer on it, or none in the table, is no network.

    The timer stays due, as Core draws it only in the arm it enters.
    """
    conns = [
        a_conn(i, automatic=True, address=peer_address(f"5.{i}.0.1", 1))
        for i in range(8)
    ]
    manager = a_network_manager(a_manager, conns, on)
    assert manager._next_outbound(8, 2) is None
    assert manager._next_extra_network_peer == 0


def test_the_network_peer_waits_for_its_timer(a_manager: AManagerFactory) -> None:
    """`now > next_extra_network_peer`, drawn as the manager runs."""
    manager = a_network_manager(a_manager, [], {Network.IPV6: V6})
    manager._next_extra_network_peer = math.inf
    assert manager._next_outbound(8, 2) is None


def test_the_network_peer_timer_is_drawn_as_the_manager_runs(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run` draws Core's `next_extra_network_peer`, five minutes on average."""
    monkeypatch.setattr(manager_module, "_exponential_delay", lambda mean: mean)
    manager = a_manager(listen=False, max_connections=0)
    before = time.time()
    manager.start()
    wait_until(manager.loop.is_running)
    assert before + 300 <= manager._next_extra_network_peer <= time.time() + 300


def test_the_network_counts_are_core_s_manual_and_full_relay_peers(
    a_manager: AManagerFactory,
) -> None:
    """`m_network_conn_counts`: `IsManualOrFullOutboundConn`, by `GetNetwork`.

    A pending peer counts; an inbound, block-relay-only, feeler or
    addr-fetch peer does not -- `IsManualOrFullOutboundConn` answers
    `false` for `ADDR_FETCH` too. A 6to4 address is IPv6 here, where
    `net_class` says IPv4.
    """
    manager = a_manager(
        [
            a_conn(1, automatic=True, address=peer_address("5.1.0.1", 1)),
            a_conn(2, address=peer_address("2002:0102:0304::1", 1)),
            a_conn(3, inbound=True, address=peer_address("5.3.0.1", 1)),
            a_conn(4, automatic=True, block_relay=True),
            a_conn(5, automatic=True, feeler=True),
            a_conn(6, addr_fetch=True, address=peer_address("5.6.0.1", 1)),
        ]
    )
    manager.pending_connections[7] = a_conn(
        7, automatic=True, address=peer_address("5.6.0.1", 1)
    )
    assert manager.network_conn_counts() == {Network.IPV4: 2, Network.IPV6: 1}


# `ThreadOpenConnections`' `nTries > 100`
_MAX_DRAWS = 100


def a_dialling_manager(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    draws: Sequence[NetworkAddressV2],
    **kwargs: Any,
) -> tuple[P2pManager, list[None], list[NetworkAddressV2]]:
    """Build a manager drawing `draws` in turn, recording what it dials."""
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    drawn, draw = draws_of(*draws)
    peer_db = a_peer_db_stub(is_empty=False, random_address=draw)
    return a_manager(peer_db=peer_db, **kwargs), drawn, dialled


def tries_of(manager: P2pManager) -> dict[bytes, float]:
    """Return the tries `a_peer_db_stub`'s `attempt` recorded."""
    return cast("dict[bytes, float]", cast("Any", manager.peer_db).tries)


@pytest.mark.parametrize(
    ("passed_over", "addnode_args"),
    [
        (peer_address("1.2.3.4", 8333, services=ServiceFlags.NODE_NETWORK), ()),
        (a_full_node("1.2.3.4", 22), ()),
        (a_full_node("1.2.3.4", 8333), ("1.2.3.4",)),
    ],
    ids=["missing-services", "bad-port", "addnode"],
)
def test_a_draw_core_passes_over_is_followed_by_another(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    passed_over: NetworkAddressV2,
    addnode_args: tuple[str, ...],
) -> None:
    """ISS 1224: each of `ThreadOpenConnections`' `continue`s draws again."""
    other = a_full_node("5.6.7.8", 8333)
    manager, drawn, dialled = a_dialling_manager(
        a_manager, monkeypatch, [passed_over, other], addnode_args=addnode_args
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == 2
    assert dialled == [other]


def test_a_recently_tried_draw_is_followed_by_another(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1224: an address dialled under ten minutes ago is passed over."""
    tried = a_full_node("1.2.3.4", 8333)
    other = a_full_node("5.6.7.8", 8333)
    manager, drawn, dialled = a_dialling_manager(
        a_manager, monkeypatch, [tried, tried, other]
    )
    tries_of(manager)[endpoint_key(tried)] = time.time() - (10 * 60 - 5)
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == 3
    assert dialled == [other]


def test_a_try_ten_minutes_old_is_not_recent(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1224: `current_time - addr_last_try < 10min` is what passes over."""
    tried = a_full_node("1.2.3.4", 8333)
    manager, _, dialled = a_dialling_manager(a_manager, monkeypatch, [tried])
    now = time.time()
    # one clock for the record and the pass, so ten minutes is exact
    monkeypatch.setattr(time, "time", lambda: now)
    tries_of(manager)[endpoint_key(tried)] = now - 10 * 60
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled == [tried]


@pytest.mark.parametrize(
    ("address", "recent", "draws"),
    [(a_full_node("1.2.3.4", 8333), True, 30), (a_full_node("1.2.3.4", 22), False, 50)],
    ids=["recently-tried", "bad-port"],
)
def test_a_skip_core_bounds_by_draws_gives_way_at_its_bound(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    address: NetworkAddressV2,
    *,
    recent: bool,
    draws: int,
) -> None:
    """ISS 1224: `nTries < 30` and `nTries < 50`, `nTries` counting this draw.

    The same address drawn every time is passed over until the draw the
    bound names, and dialled there.
    """
    manager, drawn, dialled = a_dialling_manager(
        a_manager, monkeypatch, [address] * _MAX_DRAWS
    )
    if recent:
        manager.peer_db.attempt(address)
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == draws
    assert dialled == [address]


@pytest.mark.parametrize(
    "address",
    [
        peer_address("1.2.3.4", 8333, services=ServiceFlags.NODE_WITNESS),
        a_full_node("1.2.3.4", 8333),
    ],
    ids=["missing-services", "addnode"],
)
def test_a_skip_core_does_not_bound_holds_for_every_draw(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    address: NetworkAddressV2,
) -> None:
    """ISS 1224: the services and `-addnode` checks have no draw bound."""
    manager, drawn, dialled = a_dialling_manager(
        a_manager, monkeypatch, [address] * _MAX_DRAWS, addnode_args=("1.2.3.4",)
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(drawn) == _MAX_DRAWS
    assert dialled == []


@pytest.mark.parametrize(
    ("addnode_args", "address", "named"),
    [
        (("1.2.3.4",), a_full_node("1.2.3.4", 18444), True),
        (("1.2.3.4:8333",), a_full_node("1.2.3.4", 8333), True),
        (("1.2.3.4:8333",), a_full_node("1.2.3.4", 18444), False),
        (("2001:db8::1",), a_full_node("2001:db8::1", 18444), True),
        (("[2001:db8::1]:8333",), a_full_node("2001:db8::1", 8333), True),
        (("[2001:db8::1]:8333",), a_full_node("2001:db8::1", 18444), False),
        # compared as text, as Core compares it
        (("2001:db8:0::1",), a_full_node("2001:db8::1", 8333), False),
        # 23 and 24 distinct values, "1.2.3.4" one of them: `_added_peers`
        # is a `dict`, keyed on the value as given, so a repeated identical
        # value would not reach the bound the way a repetition in Core's
        # own `m_added_node_params` vector does -- distinct values are
        # what actually drives `_added_node`'s own `len(...)` read
        # (btclib-org/btclib-node#1350).
        (
            ("1.2.3.4", *(f"10.0.0.{i}" for i in range(22))),
            a_full_node("1.2.3.4", 8333),
            True,
        ),
        (
            ("1.2.3.4", *(f"10.0.0.{i}" for i in range(23))),
            a_full_node("1.2.3.4", 8333),
            False,
        ),
    ],
)
def test_an_addnode_value_names_a_draw_as_added_nodes_contain_does(
    a_manager: AManagerFactory,
    addnode_args: tuple[str, ...],
    address: NetworkAddressV2,
    *,
    named: bool,
) -> None:
    """ISS 1224: Core's `AddedNodesContain`, and its bound of 24 values."""
    manager = a_manager(addnode_args=addnode_args)
    assert manager._added_node(address) is named


@pytest.mark.parametrize("dialler", ["automatic", "connect"])
def test_every_dial_records_its_try(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, dialler: str
) -> None:
    """ISS 1277: Core's `ConnectNode` calls `Attempt` for every dial.

    The automatic dial's and `async_connect`'s alike, the latter being
    the `-connect`/`-addnode` redial's and the `addnode` RPC's, whether
    or not the dial comes up.
    """
    address = a_full_node("5.6.7.8", 8333)
    manager, _, dialled = a_dialling_manager(a_manager, monkeypatch, [address])
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    if dialler == "automatic":
        asyncio.run(manager._maybe_dial_more_peers())
    else:
        asyncio.run(manager.async_connect(address))
    assert dialled == [address]
    assert tries_of(manager) == {endpoint_key(address): now}


@pytest.mark.parametrize("dialler", ["automatic", "connect", "connect_host"])
def test_network_active_false_refuses_every_dial(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, dialler: str
) -> None:
    """`OpenNetworkConnection`'s own `!fNetworkActive` gate, every dial route.

    The automatic dial's (`_maybe_dial_more_peers`), `async_connect`'s
    (the `-connect`/`-addnode` redial) and `async_connect_host`'s
    (`onetry`, the `addnode` RPC, `addconnection`) alike -- each refuses
    before ever reaching `dial`. `dial` is left as `a_dialling_manager`'s
    own recording stub, which returns no socket rather than raising:
    `_maybe_dial_more_peers`'s own `_dial_one_draw` call is wrapped in a
    `try/except Exception` that logs and swallows, so a stub that raises
    instead -- `refuses_to_be_asked` -- would pass this same assertion
    whether the gate ran or was bypassed, the exception never reaching
    `dialled` either way.
    """
    address = a_full_node("5.6.7.8", 8333)
    manager, _, dialled = a_dialling_manager(a_manager, monkeypatch, [address])
    manager.network_active = False
    if dialler == "automatic":
        asyncio.run(manager._maybe_dial_more_peers())
    elif dialler == "connect":
        asyncio.run(manager.async_connect(address))
    else:
        asyncio.run(manager.async_connect_host("5.6.7.8", 18444))
    assert dialled == []
    assert tries_of(manager) == {}


def a_subnet(text: str) -> Subnet:
    """Parse `text` as `setban` would, asserting it parses."""
    subnet = lookup_subnet(text)
    assert subnet is not None
    return subnet


def test_a_banned_host_is_refused_with_every_slot_free(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `CreateNodeFromAcceptedSocket` refuses a banned peer outright.

    Ahead of the discouragement and the eviction, which both need the
    inbound slots nearly full: here none is taken. A host the banned
    subnet does not hold takes a slot.
    """
    port = get_random_port()
    manager = a_manager(port=port)
    manager.ban_man.ban(a_subnet("1.2.3.0/24"))
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, refused = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(refused))
        assert refused.recv(4096) == b""
        assert manager.last_connection_id == -1
        assert ("net", "connection from 1.2.3.4:50000 dropped (banned)") in logged
        _, accepted = land_an_inbound_peer(manager, "1.2.4.4", 50000)
        peers.enter_context(closing(accepted))
        wait_until(lambda: manager.last_connection_id == 0)
        manager.stop()
        manager.join(timeout=10)


def test_network_active_false_refuses_every_accepted_socket(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`CreateNodeFromAcceptedSocket`'s own `!fNetworkActive` gate.

    Ahead of the ban check even -- `1.2.3.4` is not banned here, and is
    refused all the same, the same way `test_a_banned_host_is_refused_
    with_every_slot_free` above proves the ban check runs with no slot
    taken.
    """
    port = get_random_port()
    manager = a_manager(port=port)
    manager.network_active = False
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, refused = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(refused))
        assert refused.recv(4096) == b""
        assert manager.last_connection_id == -1
        assert (
            "net",
            "connection from 1.2.3.4:50000 dropped: not accepting new connections",
        ) in logged
        manager.stop()
        manager.join(timeout=10)


def test_a_banned_address_is_not_dialled(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `OpenNetworkConnection` never dials a banned address."""
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    drawn = [a_full_node("1.2.3.4", 18444), a_full_node("1.2.4.4", 18444)]
    peer_db = a_peer_db_stub(is_empty=False, random_address=drawn.pop)
    manager = a_manager(peer_db=peer_db)
    manager.ban_man.ban(a_subnet("1.2.4.0/24"))
    asyncio.run(one_pass(manager))
    asyncio.run(one_pass(manager))
    assert dialled == [a_full_node("1.2.3.4", 18444)]


def test_disconnecting_a_subnet_drops_every_connection_it_holds(
    a_manager: AManagerFactory,
) -> None:
    """Core's `DisconnectNode(CSubNet)`: every kind of connection, no other.

    Manual and pending ones included, an IPv4 peer mapped into IPv6 as
    well, and answering whether any matched.
    """
    inbound = a_conn(0, address=peer_address("1.2.3.4", 50000), inbound=True)
    manual = a_conn(1, address=peer_address("::ffff:1.2.3.5", 18444))
    pending = a_conn(2, address=peer_address("1.2.3.6", 18444), automatic=True)
    other = a_conn(3, address=peer_address("1.2.4.4", 18444), inbound=True)
    onion = a_conn(
        4, address=NetworkAddressV2(0, 0, BIP155Network.TORV3, b"\x11" * 32, 8333)
    )
    manager = a_manager([inbound, manual, other, onion])
    manager.pending_connections[2] = pending
    assert manager.disconnect_subnet(a_subnet("1.2.3.0/24")) is True
    for conn in (inbound, manual, pending):
        assert conn.stopped == [True]
    assert not other.stopped
    assert not onion.stopped
    assert manager.disconnect_subnet(a_subnet("5.6.7.8")) is False


def test_set_network_active_drops_every_held_connection(
    a_manager: AManagerFactory,
) -> None:
    """Core's `DisconnectNodes` sweep once `fNetworkActive` reads false.

    Inbound, manual and pending alike, a manual one included -- the
    same unconditional `DisconnectNode(CSubNet)` shape
    `test_disconnecting_a_subnet_drops_every_connection_it_holds` above
    already argues, `set_network_active` running it at once rather than
    waiting on the next `manage_connections` pass.
    """
    inbound = a_conn(0, inbound=True)
    manual = a_conn(1)
    pending = a_conn(2, automatic=True)
    manager = a_manager([inbound, manual])
    manager.pending_connections[2] = pending
    manager.set_network_active(active=False)
    for conn in (inbound, manual, pending):
        assert conn.stopped == [True]
    assert manager.network_active is False
    assert manager.get_network_active() is False


def test_set_network_active_is_a_no_op_once_already_set(
    a_manager: AManagerFactory,
) -> None:
    """Core's own early `if (fNetworkActive == active) return;`.

    This guards `set_network_active` itself against a redundant call,
    not a claim that the whole node only ever sweeps once: past this,
    `test_manage_connections_sweeps_a_dial_that_registers_after_the_flip`
    below is where `manage_connections`'s own repeated sweep, every
    pass while still inactive, is what actually answers a connection
    that registers after this method's own one-shot call has already
    run. A manager starts active, so setting it active again drops
    nothing; setting it inactive twice in a row calls this method once,
    `stop()` once with it -- the second call never reaches the sweep at
    all.
    """
    conn = a_conn(0)
    manager = a_manager([conn])
    manager.set_network_active(active=True)
    assert conn.stopped == []
    manager.set_network_active(active=False)
    manager.set_network_active(active=False)
    assert conn.stopped == [True]


def test_set_network_active_re_enabling_drops_nothing(
    a_manager: AManagerFactory,
) -> None:
    """Flipping back to `true` touches no connection, past ones included.

    The one shape the two tests above do not reach: `active=True` past
    the early-return guard, once the manager already reads `false` --
    `not active` false with the guard already behind it, where the
    other two tests only ever see this line on `false` or on the guard
    itself.
    """
    conn = a_conn(0)
    manager = a_manager([conn])
    manager.set_network_active(active=False)
    assert conn.stopped == [True]
    manager.set_network_active(active=True)
    assert conn.stopped == [True]
    assert manager.network_active is True
    assert manager.get_network_active() is True


def test_manage_connections_sweeps_a_dial_that_registers_after_the_flip(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dial that registers after the flip is still dropped.

    `set_network_active`'s own sweep only stops what is already held
    the instant it runs. A dial already past `async_connect`'s own
    `if not self.network_active` gate when the flip happens, still
    connecting, registers into `pending_connections` only once `dial`
    itself returns -- after the flip, and after that one-shot sweep has
    already run and found nothing. Core's own `DisconnectNodes` answers
    this by running every pass of `ThreadSocketHandler` while
    `!fNetworkActive` (`src/net.cpp:1955-1963`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag) rather than once on the
    flip; `manage_connections`'s own repeated sweep, once every 0.1s
    pass, is this tree's match for it, and is what this test is for:
    `connect` is called while still active, the flip follows once `dial`
    has been entered, and `dial` itself is delayed 0.5s past that, so the
    connection registers a full four sweep passes after the flip already
    ran. The flip waits for `dial` rather than for a fixed time: a
    manager loop that has not yet run `async_connect` when the flip
    lands finds the network inactive, returns, and nothing ever
    registers.
    `connect` rather than `connect_host`: this is about the sweep, not
    the resolve pipeline `async_connect_host` alone runs, and `connect`
    takes an already-resolved address straight to `dial` the way
    `async_connect`'s own docstring describes.

    The connection is read off `create_connection`, not polled out of
    `pending_connections`: the sweep removes it about 0.15s after it
    registers, and a poll starved for that long never sees it.

    The final wait is bounded well under `_PEER_CONNECT_TIMEOUT`'s own
    60s, deliberately: `_prune_stale_connections` drops any
    `pending_connections` entry that old regardless of
    `network_active`, so a bound left at `wait_until`'s own 60s default
    would still pass with the per-pass sweep this test exists to cover
    removed entirely, the generic handshake timeout closing the
    connection instead and the assertion below never telling the two
    apart -- measured by running this test with
    `manage_connections`'s own `self._disconnect_if_inactive()` call
    deleted, which still passed at the 60s default and only failed once
    bounded here.
    """
    ours, theirs = socket.socketpair()

    dialling = threading.Event()
    registered = []

    async def delayed_dial(address: NetworkAddressV2) -> socket.socket:
        dialling.set()
        await asyncio.sleep(0.5)
        return ours

    monkeypatch.setattr(manager_module, "dial", delayed_dial)
    manager = a_manager()
    create_connection = manager.create_connection

    def recording_create_connection(*args: Any, **kwargs: Any) -> None:
        create_connection(*args, **kwargs)
        registered.append(manager.pending_connections[manager.last_connection_id])

    monkeypatch.setattr(manager, "create_connection", recording_create_connection)
    try:
        manager.start()
        wait_until(manager.loop.is_running)
        manager.connect(a_full_node("1.2.3.4", 8333))
        wait_until(dialling.is_set)
        manager.set_network_active(active=False)
        wait_until(lambda: registered)
        (conn,) = registered
        wait_until(lambda: conn.status == P2pConnStatus.Closed, timeout=5)
    finally:
        manager.stop()
        manager.join(timeout=10)
        theirs.close()


def test_outbound_type_counts_splits_the_automatic_held_by_kind(
    a_manager: AManagerFactory,
) -> None:
    """A feeler and an addr-fetch count toward neither full- nor block-relay."""
    full = a_conn(0, automatic=True)
    block = a_conn(1, automatic=True, block_relay=True)
    feeler = a_conn(2, automatic=True, feeler=True)
    fetched = a_conn(3, addr_fetch=True)
    manager = a_manager([full, block, feeler, fetched])
    automatic = manager._automatic_outbound()
    assert manager_module._outbound_type_counts(automatic) == (1, 1)


def test_automatic_outbound_gathers_every_kind_semoutbound_would_grant(
    a_manager: AManagerFactory,
) -> None:
    """The connections the shared pool counts: automatic and addr-fetch ones.

    `fetched` is dialled with `automatic` left `False`, as
    `_process_addr_fetch` dials, and Core's `ProcessAddrFetch` still
    takes a `semOutbound` grant for it. `inbound` and `manual` count
    toward neither: an inbound connection takes no grant in Core, and a
    manual one returns early from `AddConnection`'s switch.
    """
    full = a_conn(0, automatic=True)
    block = a_conn(1, automatic=True, block_relay=True)
    feeler = a_conn(2, automatic=True, feeler=True)
    fetched = a_conn(3, addr_fetch=True)
    # Never a real shape -- `INBOUND` and an automatic dial type are
    # mutually exclusive in Core -- but it is what isolates the
    # `not conn.inbound` guard.
    inbound = a_conn(4, inbound=True, automatic=True)
    manual = a_conn(5)
    manager = a_manager([full, block, feeler, fetched, inbound, manual])
    assert len(manager._automatic_outbound()) == 4


def test_reserve_automatic_slot_counts_a_reservation_against_the_pool(
    a_manager: AManagerFactory,
) -> None:
    """With one slot of the pool left, the second reservation is refused.

    Ten held of a pool of eleven: the first reservation takes the last
    slot, and the second is refused on the reservation alone, no
    connection having registered in between. After the release, a
    reservation is granted again.
    """
    manager = a_manager(automatic_conns(8, 2))
    assert manager.max_automatic_outbound == 11
    assert manager.reserve_automatic_slot() is not None
    assert manager.reserve_automatic_slot() is None
    assert manager.reserve_automatic_slot("feeler") is None
    manager.release_automatic_slot()
    assert manager.reserve_automatic_slot("feeler") is not None


@pytest.mark.parametrize(
    ("connection_type", "held"),
    [
        ("outbound-full-relay", automatic_conns(7, 0)),
        ("block-relay-only", automatic_conns(0, 1)),
    ],
)
def test_reserve_automatic_slot_counts_a_reservation_against_the_per_type_cap(
    a_manager: AManagerFactory, connection_type: str, held: list[Any]
) -> None:
    """One below a per-type cap, a second reservation of that type is refused.

    The pool has room for both, so only the per-type count, reservations
    included, refuses the second. The other capped type is not affected,
    and the release frees the slot for the same type.
    """
    manager = a_manager(held)
    other = (
        "block-relay-only"
        if connection_type == "outbound-full-relay"
        else "outbound-full-relay"
    )
    assert manager.reserve_automatic_slot(connection_type) is not None
    assert manager.reserve_automatic_slot(connection_type) is None
    assert manager.reserve_automatic_slot(other) is not None
    manager.release_automatic_slot(connection_type)
    assert manager.reserve_automatic_slot(connection_type) is not None


@pytest.mark.parametrize("connection_type", ["addr-fetch", "feeler", None])
def test_reserve_automatic_slot_sets_no_per_type_cap_for_the_others(
    a_manager: AManagerFactory, connection_type: str | None
) -> None:
    """Core sets no per-type cap for `ADDR_FETCH` or `FEELER`: only the pool."""
    manager = a_manager(automatic_conns(8, 2))
    assert manager.reserve_automatic_slot("outbound-full-relay") is None
    assert manager.reserve_automatic_slot("block-relay-only") is None
    assert manager.reserve_automatic_slot(connection_type) is not None


def test_addconnection_back_to_back_stops_at_the_per_type_cap(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One below the full-relay cap, a second `addconnection` is refused.

    Core's `AddConnection` dials synchronously, so its second call counts
    the first call's node. Here the dial is scheduled and has not
    registered when the second call checks: the first call's
    reservation is what refuses it. `connect_typed` is recorded and
    never dials, so no connection registers in between.
    """
    dialled: list[str] = []
    manager = a_manager(automatic_conns(7, 0))
    monkeypatch.setattr(
        manager, "connect_typed", lambda dest, *args, **kwargs: dialled.append(dest)
    )
    node = cast(
        "Node",
        SimpleNamespace(
            chain=manager.node.chain, config=manager.node.config, p2p_manager=manager
        ),
    )
    params = ["1.2.3.4:18444", "outbound-full-relay", False]
    add_connection(node, cast("Any", None), params)
    with pytest.raises(RpcError) as raised:
        add_connection(node, cast("Any", None), ["5.6.7.8:18444", *params[1:]])
    assert raised.value.code == RPCErrorCode.CLIENT_NODE_CAPACITY_REACHED
    assert dialled == ["1.2.3.4:18444"]


def test_process_addr_fetch_holds_a_slot_across_the_dial_and_releases_it(
    a_manager: AManagerFactory,
) -> None:
    """A slot is held across the dial, and released on return and on raise."""
    held_during: list[int] = []

    async def dials(*args: object, **kwargs: object) -> None:
        held_during.append(manager._reserved_outbound.total())

    async def raises(*args: object, **kwargs: object) -> NoReturn:
        held_during.append(manager._reserved_outbound.total())
        raise OSError

    manager = a_manager()
    for connect_host in (dials, raises):
        manager.async_connect_host = connect_host  # type: ignore[method-assign]
        manager._addr_fetches.append(("seed.example", 18444))
        asyncio.run(manager._process_addr_fetch())
        assert manager._reserved_outbound.total() == 0
    assert held_during == [1, 1]


def test_an_inactive_network_still_seeds_and_releases_the_grant(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `ThreadOpenConnections` seeds whatever `fNetworkActive` reads.

    Only `OpenNetworkConnection` refuses while the network is inactive,
    past the grant, the fixed seeds and the `-seednode` queue
    (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag). Both
    seeding steps run, nothing is dialled, and the grant is released.
    """
    address = a_full_node("5.6.7.8", 8333)
    manager, _, dialled = a_dialling_manager(a_manager, monkeypatch, [address])
    seeded: list[str] = []
    monkeypatch.setattr(
        manager, "_maybe_add_fixed_seeds", lambda: seeded.append("fixed")
    )
    monkeypatch.setattr(
        manager, "_maybe_add_seednode", lambda: seeded.append("seednode")
    )
    manager.network_active = False
    asyncio.run(manager._maybe_dial_more_peers())
    assert seeded == ["fixed", "seednode"]
    assert dialled == []
    assert manager._reserved_outbound.total() == 0


def test_the_ban_list_is_written_once_every_interval(
    a_manager: AManagerFactory, tmp_path: Path
) -> None:
    """Core's scheduler dumps the ban list every `DUMP_BANS_INTERVAL`.

    A ban ending in the meantime is swept and written out then, rather
    than only at the next change or at stop.
    """
    path = tmp_path / "banlist.json"
    ban_man = BanMan(path, Logger())
    ban_man.ban(a_subnet("1.2.3.4"), 1_000)
    manager = a_manager()
    manager.ban_man = ban_man
    with ban_man._lock:
        ban_man._banned = {
            subnet: replace(entry, ban_until=entry.ban_until - 2_000)
            for subnet, entry in ban_man._banned.items()
        }
    # a second either side of the interval: `last + interval - last` is not
    # exactly `interval` for every `time.monotonic()` reading
    due = manager._last_ban_dump + DUMP_BANS_INTERVAL
    manager._maybe_dump_banlist(due - 1)
    assert "1.2.3.4/32" in path.read_text(encoding="utf-8")
    manager._maybe_dump_banlist(due + 1)
    assert "1.2.3.4/32" not in path.read_text(encoding="utf-8")


def test_a_feeler_passes_over_an_address_tried_recently_and_records_its_own(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1096: Core's recent-try `continue` holds of a feeler's draw too.

    The address tried a second ago is drawn until the 30th try, where the
    `continue` stops applying, and dialled then; the dial's own attempt
    is what the table keeps for it afterwards.
    """
    new = peer_address("5.6.7.8", 18444, services=FULL_NODE)
    counted: list[None] = []

    def count() -> NetworkAddressV2:
        counted.append(None)
        return new

    manager, made = a_feeler_manager(a_manager, monkeypatch, None)
    manager.peer_db = a_peer_db_stub(is_empty=False, random_new_address=count)
    before = time.time()
    tries_of(manager)[endpoint_key(new)] = before - 1
    asyncio.run(manager._maybe_dial_more_peers())
    assert len(counted) == manager_module._RECENT_TRY_DRAWS
    assert made
    assert tries_of(manager)[endpoint_key(new)] >= before


def test_an_addr_fetch_peer_misbehaving_is_discouraged(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1588: only a manual peer is spared, and an addr-fetch one is not.

    It is dialled with `automatic` false, as a manual peer is, and is
    told apart by `addr_fetch`.
    """
    misbehaving = a_conn(0, addr_fetch=True)
    manager = a_manager([misbehaving])
    assert manager.maybe_discourage_and_disconnect(misbehaving) is True
    assert manager.is_discouraged(misbehaving.address)
    assert misbehaving.stopped == [True]


@pytest.mark.parametrize("kind", ["inbound", "automatic", "manual"])
def test_a_no_ban_peer_is_never_discouraged(
    a_manager: AManagerFactory, kind: str
) -> None:
    """ISS 1320: Core's `MaybeDiscourageAndDisconnect` spares a `NoBan` peer.

    Whatever its kind: nothing is dropped and nothing discouraged.
    """
    misbehaving = a_conn(
        0,
        inbound=kind == "inbound",
        automatic=kind == "automatic",
        permissions=NetPermissionFlags.NO_BAN,
    )
    manager = a_manager([misbehaving])
    assert manager.maybe_discourage_and_disconnect(misbehaving) is False
    assert not manager.is_discouraged(misbehaving.address)
    assert not misbehaving.stopped


def test_a_peer_holding_download_alone_is_discouraged(
    a_manager: AManagerFactory,
) -> None:
    """`NoBan` holds `Download`, and `Download` does not hold `NoBan`."""
    misbehaving = a_conn(0, inbound=True, permissions=NetPermissionFlags.DOWNLOAD)
    manager = a_manager([misbehaving])
    assert manager.maybe_discourage_and_disconnect(misbehaving) is True


def test_an_eviction_candidate_is_no_ban_where_its_peer_holds_the_permission() -> None:
    """ISS 1320: `m_noban` is read off the connection's permissions."""
    conn = a_conn(1, inbound=True)
    conn.__dict__.update(
        connected_time=0,
        min_ping_time=0.0,
        last_novel_block_time=0,
        last_novel_tx_time=0,
        has_all_wanted_services=False,
        keyed_net_group=0,
        prefer_evict=False,
        version_message=None,
    )
    assert not manager_module._eviction_candidate(conn).noban
    conn.permissions = NetPermissionFlags.DOWNLOAD
    assert not manager_module._eviction_candidate(conn).noban
    conn.permissions = NetPermissionFlags.NO_BAN
    assert manager_module._eviction_candidate(conn).noban


@pytest.mark.parametrize(
    ("onion", "network"), [(True, Network.ONION), (False, Network.IPV4)]
)
def test_an_eviction_candidate_is_on_the_network_its_peer_is_reached_over(
    *, onion: bool, network: Network
) -> None:
    """ISS 1644: `m_network` is `ConnectedThroughNetwork`, onion if tagged."""
    conn = a_conn(
        1, inbound=True, inbound_onion=onion, address=peer_address("1.2.3.4", 1)
    )
    conn.__dict__.update(
        connected_time=0,
        min_ping_time=0.0,
        last_novel_block_time=0,
        last_novel_tx_time=0,
        has_all_wanted_services=False,
        keyed_net_group=0,
        prefer_evict=False,
        version_message=None,
    )
    assert manager_module._eviction_candidate(conn).network == network


def test_a_banned_host_holding_no_ban_is_accepted_with_its_permissions(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1320: Core's `rpc_setban` scenario, at the accept path.

    The ban stands, and the one host the whitelist names connects past it,
    holding what it is granted; the next host of the subnet is refused.
    """
    manager = a_manager(port=get_random_port())
    manager.ban_man.ban(a_subnet("1.2.3.0/24"))
    manager.whitelist = Whitelist.parse(["1.2.3.4"])
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, accepted = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(accepted))
        wait_until(lambda: 0 in manager.pending_connections)
        assert manager.pending_connections[0].permissions == (
            NetPermissionFlags.NO_BAN
            | NetPermissionFlags.RELAY
            | NetPermissionFlags.MEMPOOL
        )
        _, refused = land_an_inbound_peer(manager, "1.2.3.5", 50000)
        peers.enter_context(closing(refused))
        assert refused.recv(4096) == b""
        assert manager.last_connection_id == 0
        assert manager.ban_man.is_peer_banned(peer_address("1.2.3.4", 1))
        manager.stop()
        manager.join(timeout=10)


def test_a_discouraged_host_holding_no_ban_takes_the_last_slot(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1320: Core's discouraged-host refusal needs `!NoBan`.

    `max_connections=12` leaves one inbound slot, which `1.2.3.4` is
    refused for as `test_a_discouraged_host_is_refused_where_it_would_fill_
    the_last_slot` shows. Whitelisted, it is accepted, and `prefer_evict`
    still says it was discouraged.
    """
    manager = a_manager(port=get_random_port(), max_connections=12)
    manager.discourage(peer_address("1.2.3.4", 18444))
    manager.whitelist = Whitelist.parse(["noban@1.2.3.4"])
    manager.start()
    wait_until_listening(manager)
    with ExitStack() as peers:
        _, accepted = land_an_inbound_peer(manager, "1.2.3.4", 50000)
        peers.enter_context(closing(accepted))
        wait_until(lambda: 0 in manager.pending_connections)
        conn = manager.pending_connections[0]
        assert (
            conn.permissions == NetPermissionFlags.NO_BAN | NetPermissionFlags.DOWNLOAD
        )
        assert conn.prefer_evict
        manager.stop()
        manager.join(timeout=10)


@pytest.mark.parametrize(
    ("kind", "granted"), [("manual", True), ("automatic", False), ("addr_fetch", False)]
)
def test_only_a_manual_dial_is_granted_what_out_names(
    a_manager: AManagerFactory, kind: str, *, granted: bool
) -> None:
    """ISS 1320: Core matches the outgoing ranges for a manual dial alone."""
    manager = a_manager()
    manager.whitelist = Whitelist.parse(["out,noban@1.2.3.4"])
    ours, theirs = socket.socketpair()

    async def create() -> NetPermissionFlags:
        manager.create_connection(
            ours,
            peer_address("1.2.3.4", 18444),
            inbound=False,
            automatic=kind == "automatic",
            addr_fetch=kind == "addr_fetch",
        )
        (conn,) = manager.pending_connections.values()
        assert conn.task is not None
        conn.task.cancel()
        await asyncio.sleep(0)
        return conn.permissions

    with ours, theirs:
        permissions = manager.loop.run_until_complete(create())
    assert (NetPermissionFlags.NO_BAN in permissions) is granted


_P2P_V2 = ServiceFlags.NODE_P2P_V2


@pytest.mark.parametrize(
    ("offered", "services", "expected"),
    [
        (True, _P2P_V2, True),
        (True, ServiceFlags.NODE_NETWORK, False),
        (False, _P2P_V2, False),
        (False, ServiceFlags.NODE_NETWORK, False),
    ],
)
def test_an_address_is_dialled_with_v2_where_both_ends_offer_it(
    a_manager: AManagerFactory,
    offered: bool,  # noqa: FBT001
    services: ServiceFlags,
    expected: bool,  # noqa: FBT001
) -> None:
    """Core's `addrConnect.nServices & GetLocalServices() & NODE_P2P_V2`."""
    manager = a_manager(v2transport=offered)
    address = peer_address("1.2.3.4", 18444, services=int(services))
    assert manager._use_v2transport_for(address) is expected
    assert manager.supports_v2transport() is offered


@pytest.mark.parametrize("advertised", [True, False])
@pytest.mark.parametrize("offered", [True, False])
def test_a_drawn_peer_is_dialled_with_v2_by_its_services(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    offered: bool,  # noqa: FBT001
    advertised: bool,  # noqa: FBT001
) -> None:
    """`_dial_one_draw` asks the drawn address's own services."""
    services = SEEDS_SERVICE_FLAGS | (_P2P_V2 if advertised else ServiceFlags(0))
    drawn = peer_address("9.9.9.9", 18444, services=int(services))
    manager = a_manager(
        peer_db=a_peer_db_stub(random_address=lambda: drawn), v2transport=offered
    )
    made: list[dict[str, Any]] = []

    async def answers(address: NetworkAddressV2) -> bool:
        return True

    monkeypatch.setattr(manager_module, "dial", answers)
    monkeypatch.setattr(
        manager, "create_connection", lambda sock, address, **kw: made.append(kw)
    )
    asyncio.run(
        manager._dial_one_draw(
            set(), set(), manager_module._Outbound.NETWORK, count_failures=False
        )
    )
    assert [kw["use_v2transport"] for kw in made] == [offered and advertised]


@pytest.mark.parametrize("offered", [True, False])
def test_connect_dials_with_v2_by_the_address_s_services(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    offered: bool,  # noqa: FBT001
) -> None:
    """`async_connect` dials a resolved address and decides as a draw does."""
    manager = a_manager(v2transport=offered)
    made: list[dict[str, Any]] = []

    async def answers(address: NetworkAddressV2) -> bool:
        return True

    monkeypatch.setattr(manager_module, "dial", answers)
    monkeypatch.setattr(
        manager, "create_connection", lambda sock, address, **kw: made.append(kw)
    )
    asyncio.run(
        manager.async_connect(peer_address("1.2.3.4", 18444, services=int(_P2P_V2)))
    )
    asyncio.run(manager.async_connect(peer_address("1.2.3.5", 18444)))
    assert [kw["use_v2transport"] for kw in made] == [offered, False]


@pytest.mark.parametrize("offered", [True, False])
def test_the_connect_loop_dials_with_v2_where_this_node_offers_it(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    offered: bool,  # noqa: FBT001
) -> None:
    """`-connect` attempts v2 whenever this node offers it, as Core's does."""
    manager = a_manager(connect=["1.2.3.4:8333"], v2transport=offered)
    v2: list[bool] = []
    run_a_manual_loop(manager._open_connect_peers, manager, monkeypatch, 2, v2)
    assert set(v2) == {offered}


def test_the_added_loop_dials_each_peer_by_the_choice_kept_with_it(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`-addnode` values take the node's offer, an `addnode` call its own."""
    manager = a_manager(addnode_args=["1.2.3.4:8333"], v2transport=True)
    assert manager.add_added_peer("1.2.3.5:8333", use_v2transport=False)
    assert manager.add_added_peer("1.2.3.6:8333", use_v2transport=True)
    assert manager._added_peers == {
        "1.2.3.4:8333": True,
        "1.2.3.5:8333": False,
        "1.2.3.6:8333": True,
    }
    v2: list[bool] = []
    run_a_manual_loop(manager._open_added_peers, manager, monkeypatch, 3, v2)
    assert v2 == [True, False, True]


@pytest.mark.parametrize("offered", [True, False])
def test_addr_fetch_dials_with_v2_where_this_node_offers_it(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    offered: bool,  # noqa: FBT001
) -> None:
    """Core attempts v2 for an addr-fetch whenever it offers it."""
    manager = a_manager(v2transport=offered)
    used: list[bool] = []

    async def record(
        host: str, port: int, *, addr_fetch: bool, use_v2transport: bool
    ) -> None:
        used.append(use_v2transport)

    monkeypatch.setattr(manager, "async_connect_host", record)
    manager._addr_fetches.append(("seed.example", 18444))
    asyncio.run(manager._process_addr_fetch())
    assert used == [offered]


def test_a_dialled_name_is_given_the_choice_its_caller_made(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name has no services: `async_connect_host` passes on the choice."""
    ours, theirs = socket.socketpair()

    async def connects(address: NetworkAddressV2, scope_id: int = 0) -> socket.socket:
        return ours

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _NamedLoop(["5.6.7.8"]))
    monkeypatch.setattr(manager_module, "dial", connects)
    manager = a_manager()
    made: list[dict[str, Any]] = []
    monkeypatch.setattr(
        manager, "create_connection", lambda *args, **kw: made.append(kw)
    )
    asyncio.run(manager.async_connect_host("peer.example", 18444, use_v2transport=True))
    assert [kw["use_v2transport"] for kw in made] == [True]
    theirs.close()


@pytest.mark.parametrize("offered", [True, False])
def test_an_accepted_connection_is_v2_where_this_node_offers_it(
    a_manager: AManagerFactory,
    offered: bool,  # noqa: FBT001
) -> None:
    """An inbound peer gets a `V2Transport`, which falls back to v1 itself."""
    port = get_random_port()
    manager = a_manager(port=port, v2transport=offered)
    manager.start()
    try:
        wait_until_listening(manager)
        with socket.create_connection(("127.0.0.1", port)):
            wait_until(lambda: manager.pending_connections)
            (conn,) = manager.pending_connections.values()
            assert isinstance(conn.transport, V2Transport) is offered
    finally:
        manager.stop()
        manager.join(timeout=10)


# The v1 retry of a v2 outbound connection, as Core's `DisconnectNodes`
# queues it: `remove_connection` queues it where the transport asks and
# the network is active, whatever the connection's type, and keeps the
# slot the connection held reserved. `manage_connections` drains the
# queue, and the slot is free again once the retry concludes.

_FULL = "outbound-full-relay"
_BLOCK = "block-relay-only"


@pytest.mark.parametrize(
    ("flags", "held", "reserved"),
    [
        ({"automatic": True}, True, _FULL),
        ({"automatic": True, "block_relay": True}, True, _BLOCK),
        ({"automatic": True, "feeler": True}, True, None),
        ({"addr_fetch": True}, True, None),
        ({}, False, _FULL),
    ],
    ids=["full-relay", "block-relay-only", "feeler", "addr-fetch", "manual"],
)
def test_a_connection_asking_for_v1_is_queued_with_its_slot(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    flags: dict[str, Any],
    held: bool,  # noqa: FBT001
    reserved: str | None,
) -> None:
    """Every type is queued, and an automatic one keeps its slot reserved.

    The slot is reserved under the type the connection held, so a cap
    check sees it held while the connection is gone.
    """
    conn = a_conn(
        7,
        reconnect_v1=True,
        addr_name="peer.example",
        address=peer_address("1.2.3.4", 18444),
        **flags,
    )
    manager = a_manager([conn])
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.remove_connection(7)
    (item,) = manager._reconnections
    assert item.address == conn.address
    assert item.addr_name == "peer.example"
    assert item.holds_slot is held
    assert item.connection_type == reserved
    assert manager._reserved_outbound[reserved] == (1 if held else 0)
    assert manager._reserved_outbound.total() == (1 if held else 0)
    assert logged == [("net", "retrying with v1 transport protocol for peer=7")]


@pytest.mark.parametrize(
    ("asks", "active"),
    [(False, True), (True, False), (False, False)],
    ids=["transport does not ask", "network inactive", "neither"],
)
def test_a_retry_needs_the_transport_to_ask_and_the_network_to_be_active(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    asks: bool,  # noqa: FBT001
    active: bool,  # noqa: FBT001
) -> None:
    """Without both, nothing is queued, logged or reserved."""
    conn = a_conn(7, automatic=True, reconnect_v1=asks)
    manager = a_manager([conn])
    manager.network_active = active
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.remove_connection(7)
    assert not manager._reconnections
    assert not logged
    assert manager._reserved_outbound.total() == 0


def test_removing_what_is_not_held_queues_nothing(a_manager: AManagerFactory) -> None:
    """An id nobody holds has no transport to ask."""
    manager = a_manager([a_conn(7, automatic=True, reconnect_v1=True)])
    manager.remove_connection(8)
    assert not manager._reconnections
    assert manager._reserved_outbound.total() == 0


def _queue_one(manager: P2pManager, **flags: Any) -> None:
    """Queue the retry of a connection of `manager`, as `remove_connection`."""
    conn = a_conn(
        manager.last_connection_id + 100,
        reconnect_v1=True,
        address=peer_address("1.2.3.4", 18444),
        **flags,
    )
    manager.connections[conn.id] = conn
    manager.remove_connection(conn.id)


async def _a_live_socket() -> socket.socket:
    """Return a socket `create_connection` can take, its peer closed."""
    ours, theirs = socket.socketpair()
    theirs.close()
    return ours


def test_the_retry_is_a_v1_connection_with_the_flags_of_the_first(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dial is of the same address, v1, and the slot is free after it."""
    manager = a_manager()
    dialled: list[NetworkAddressV2] = []
    seen_during: list[int] = []
    made: list[dict[str, Any]] = []

    async def dial(address: NetworkAddressV2) -> socket.socket:
        dialled.append(address)
        seen_during.append(manager._reserved_outbound.total())
        return await _a_live_socket()

    monkeypatch.setattr(manager_module, "dial", dial)

    def create_connection(
        sock: socket.socket, address: NetworkAddressV2, **kwargs: Any
    ) -> None:
        made.append(kwargs)
        sock.close()

    monkeypatch.setattr(manager, "create_connection", create_connection)
    _queue_one(manager, automatic=True, block_relay=True)
    asyncio.run(manager._perform_reconnections())
    assert dialled == [peer_address("1.2.3.4", 18444)]
    assert seen_during == [1]
    (kwargs,) = made
    assert kwargs["use_v2transport"] is False
    assert kwargs["inbound"] is False
    assert kwargs["automatic"] is True
    assert kwargs["block_relay"] is True
    assert kwargs["feeler"] is False
    assert kwargs["addr_fetch"] is False
    assert not manager._reconnections
    assert manager._reserved_outbound.total() == 0


def test_the_slot_is_released_when_the_retry_does_not_come_up(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dial that fails ends the retry, and the slot goes back."""

    async def dial(address: NetworkAddressV2) -> None:
        return None

    monkeypatch.setattr(manager_module, "dial", dial)
    manager = a_manager()
    _queue_one(manager, automatic=True)
    asyncio.run(manager._perform_reconnections())
    assert not manager.connections
    assert not manager.pending_connections
    assert manager._reserved_outbound.total() == 0


def test_the_slot_is_released_when_the_retry_raises(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry that raises is logged, frees its slot, and the next one runs."""

    async def dial(address: NetworkAddressV2) -> None:
        raise OSError

    monkeypatch.setattr(manager_module, "dial", dial)
    manager = a_manager()
    logged: list[str] = []
    monkeypatch.setattr(manager.logger, "exception", logged.append)
    _queue_one(manager, automatic=True)
    _queue_one(manager, automatic=True, block_relay=True)
    asyncio.run(manager._perform_reconnections())
    assert logged == ["Exception occurred"] * 2
    assert not manager._reconnections
    assert manager._reserved_outbound.total() == 0


def test_a_slot_held_for_a_retry_keeps_the_caps_full(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the retry dials, `reserve_automatic_slot` finds no room.

    With one automatic slot, held by the retry, a second reservation
    is refused; once the retry concludes it succeeds.
    """
    manager = a_manager()
    manager.max_automatic_outbound = 1
    answers: list[bool] = []

    async def dial(address: NetworkAddressV2) -> None:
        answers.append(manager.reserve_automatic_slot() is not None)

    monkeypatch.setattr(manager_module, "dial", dial)
    _queue_one(manager, automatic=True)
    asyncio.run(manager._perform_reconnections())
    assert answers == [False]
    assert manager.reserve_automatic_slot() is not None


def test_a_manual_retry_takes_no_slot(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `-connect` or `-addnode` peer held no outbound slot, and has none."""
    manager = a_manager()
    answers: list[int] = []

    async def dial(address: NetworkAddressV2) -> None:
        answers.append(manager._reserved_outbound.total())

    monkeypatch.setattr(manager_module, "dial", dial)
    _queue_one(manager)
    asyncio.run(manager._perform_reconnections())
    assert answers == [0]


def test_a_retry_by_name_resolves_the_name_again_in_v1(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection dialled by name is retried by name, as `m_dest` is."""
    manager = a_manager()
    calls: list[tuple[Any, ...]] = []

    async def connect_host(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(manager, "async_connect_host", connect_host)
    _queue_one(manager, automatic=True, feeler=True, addr_name="peer.example")
    asyncio.run(manager._perform_reconnections())
    ((args, kwargs),) = calls
    assert args == ("peer.example", manager.node.chain.port)
    assert kwargs == {
        "addr_fetch": False,
        "automatic": True,
        "block_relay": False,
        "feeler": True,
        "use_v2transport": False,
    }


@pytest.mark.parametrize("refusal", ["inactive", "held", "discouraged", "banned"])
def test_a_retry_is_refused_as_opening_a_connection_is(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """An inactive network, a held, discouraged or banned address: no dial."""

    async def dial(address: NetworkAddressV2) -> None:
        # unreached unless the refusal under test is skipped
        pytest.fail("dialled")  # pragma: no cover -- see above

    monkeypatch.setattr(manager_module, "dial", dial)
    manager = a_manager()
    _queue_one(manager, automatic=True)
    address = peer_address("1.2.3.4", 18444)
    if refusal == "inactive":
        manager.network_active = False
    elif refusal == "held":
        manager.connections[1] = a_conn(1, address=peer_address("1.2.3.4", 9))
    elif refusal == "discouraged":
        manager.discourage(address)
    else:
        monkeypatch.setattr(manager.ban_man, "is_peer_banned", lambda _: True)
    asyncio.run(manager._perform_reconnections())
    assert manager._reserved_outbound.total() == 0
    assert not manager._reconnections


def test_the_retries_run_in_the_order_they_were_queued(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue is first in, first out."""
    order: list[bytes] = []

    async def dial(address: NetworkAddressV2) -> None:
        order.append(address.address)

    monkeypatch.setattr(manager_module, "dial", dial)
    manager = a_manager()
    for last in (1, 2, 3):
        conn = a_conn(
            50 + last,
            reconnect_v1=True,
            automatic=True,
            address=peer_address(f"1.2.3.{last}", 18444),
        )
        manager.connections[conn.id] = conn
        manager.remove_connection(conn.id)
    asyncio.run(manager._perform_reconnections())
    assert [o[-1] for o in order] == [1, 2, 3]


def test_the_addr_fetch_loop_drains_the_queue(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass of `_open_addr_fetches` runs the queued retries."""
    dialled: list[NetworkAddressV2] = []

    async def dial(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", dial)
    manager = a_manager()
    monkeypatch.setattr(manager, "_process_addr_fetch", AsyncMock())
    _queue_one(manager, automatic=True)

    async def one_step() -> None:
        task = asyncio.ensure_future(manager._open_addr_fetches())
        await asyncio.sleep(0.05)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    asyncio.run(one_step())
    assert len(dialled) == 1
    assert not manager._reconnections


def test_a_name_retry_that_hangs_does_not_stop_the_housekeeping(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name takes seconds to resolve and dial; pruning goes on (#1366)."""
    manager = a_manager()
    started: list[bool] = []
    pruned: list[float] = []

    async def hangs(*args: Any, **kwargs: Any) -> None:
        started.append(True)
        await asyncio.sleep(30)

    monkeypatch.setattr(manager, "async_connect_host", hangs)
    monkeypatch.setattr(manager, "_process_addr_fetch", AsyncMock())
    monkeypatch.setattr(manager, "_prune_stale_connections", pruned.append)
    _queue_one(manager, automatic=True, addr_name="peer.example")

    async def run() -> None:
        tasks = [
            asyncio.ensure_future(manager.manage_connections()),
            asyncio.ensure_future(manager._open_addr_fetches()),
        ]
        await asyncio.sleep(0.8)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run())
    assert started == [True]
    assert len(pruned) >= 4
    assert manager._reserved_outbound.total() == 0


def test_a_retry_stamps_the_attempt_and_counts_no_failure(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`fCountFailure=false`: `attempt` is called and only stamps the time."""

    async def dial(address: NetworkAddressV2) -> None:
        return None

    monkeypatch.setattr(manager_module, "dial", dial)
    peer_db = a_peer_db_stub()
    manager = a_manager(peer_db=peer_db)
    _queue_one(manager, automatic=True)
    asyncio.run(manager._perform_reconnections())
    assert list(peer_db.tries) == [endpoint_key(peer_address("1.2.3.4", 18444))]


def test_a_manual_retry_counts_as_held_for_addnode(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core moves the `semAddnode` grant into the entry: the peer stays held."""
    manager = a_manager()
    manager.add_added_peer("1.2.3.4:18444")
    manager.add_added_peer("peer.example")
    _queue_one(manager)
    _queue_one(manager, addr_name="peer.example")
    seen: list[int] = []

    async def look(*args: Any, **kwargs: Any) -> None:
        seen.append(manager._added_held())

    monkeypatch.setattr(manager, "async_connect_host", look)
    monkeypatch.setattr(manager_module, "dial", lambda address: look())
    assert manager._added_held() == 2
    asyncio.run(manager._perform_reconnections())
    assert seen == [2, 2]
    assert manager._added_held() == 0


def test_stopping_clears_the_queue(a_manager: AManagerFactory) -> None:
    """Core's `StopNodes` clears `m_reconnections`."""
    manager = a_manager()
    _queue_one(manager, automatic=True)
    manager.stop()
    assert not manager._reconnections


def test_a_retry_of_an_address_on_no_reachable_network_holds_no_endpoint(
    a_manager: AManagerFactory,
) -> None:
    """`_held_for_added` skips an address `ip_and_port` cannot name."""
    manager = a_manager()
    conn = a_conn(7, reconnect_v1=True, automatic=True, address=_ONION)
    manager.connections[7] = conn
    manager.remove_connection(7)
    assert manager._held_for_added() == (set(), set())


def test_a_retry_runs_while_the_addr_fetch_arm_hangs(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_open_added_peers` drains the queue too."""
    manager = a_manager()
    dialled: list[NetworkAddressV2] = []

    async def hangs() -> None:
        await asyncio.sleep(30)

    async def dial(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager, "_process_addr_fetch", hangs)
    monkeypatch.setattr(manager_module, "dial", dial)
    _queue_one(manager, automatic=True)

    async def run() -> None:
        tasks = [
            asyncio.ensure_future(manager._open_addr_fetches()),
            asyncio.ensure_future(manager._open_added_peers()),
        ]
        await asyncio.sleep(0.3)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(run())
    assert len(dialled) == 1
    assert manager._reserved_outbound.total() == 0


# `-v1transport` off: what the draw leaves out, what is dialled with v2, and
# what a v1 retry or an inbound v1 peer meets.

_NOT_V2_BUT_FULL = FULL_NODE | ServiceFlags.NODE_BLOOM


@pytest.mark.parametrize(
    ("v1transport", "services", "expected"),
    [
        (True, _NOT_V2_BUT_FULL, False),
        (False, _NOT_V2_BUT_FULL, True),
        (False, FULL_NODE | _P2P_V2, False),
        # a seed's recorded services are exempt, and nothing else is
        (False, SEEDS_SERVICE_FLAGS, False),
        (True, SEEDS_SERVICE_FLAGS, False),
        (False, SEEDS_SERVICE_FLAGS | ServiceFlags.NODE_NETWORK_LIMITED, True),
    ],
)
def test_v1_only_is_an_address_without_p2p_v2_unless_it_is_a_seed(
    a_manager: AManagerFactory,
    v1transport: bool,  # noqa: FBT001
    services: ServiceFlags,
    expected: bool,  # noqa: FBT001
) -> None:
    """Without `-v1transport` only `NODE_P2P_V2` or a seed's flags dial."""
    manager = a_manager(v2transport=True, v1transport=v1transport)
    address = peer_address("1.2.3.4", 18444, services=int(services))
    assert manager._v1_only(address) is expected


@pytest.mark.parametrize("feeler", [True, False])
@pytest.mark.parametrize(("v1transport", "passed_over"), [(False, True), (True, False)])
def test_the_draw_passes_over_a_v1_only_address_without_v1transport(
    a_manager: AManagerFactory,
    v1transport: bool,  # noqa: FBT001
    passed_over: bool,  # noqa: FBT001
    feeler: bool,  # noqa: FBT001
) -> None:
    """`_passed_over` leaves out what only speaks v1, a feeler's draw too."""
    manager = a_manager(v2transport=True, v1transport=v1transport)
    address = peer_address("1.2.3.4", 18444, services=int(_NOT_V2_BUT_FULL))
    assert manager._passed_over(address, 0, time.time(), feeler=feeler) is passed_over


@pytest.mark.parametrize("status", [NodeStatus.HeaderSynced, NodeStatus.BlockSynced])
@pytest.mark.parametrize(("age", "passed_over"), [(0, False), (144 * 600, True)])
def test_the_draw_takes_a_limited_address_only_while_the_tip_is_recent(
    a_manager: AManagerFactory,
    status: NodeStatus,
    age: int,
    passed_over: bool,  # noqa: FBT001
) -> None:
    """ISS 2169: `has_all_desirable_services`, by the tip's age alone.

    Core's `ThreadOpenConnections` holds a draw to
    `HasAllDesirableServiceFlags`, which takes a `NODE_NETWORK_LIMITED`
    address while the tip is under 144 target spacings old, whatever this
    node's sync state.
    """
    now = 1_700_000_000
    clock_module.set_mock_time(now)
    manager = a_manager(status=status)
    manager.node.best_block_time = now - age
    services = ServiceFlags.NODE_NETWORK_LIMITED | ServiceFlags.NODE_WITNESS
    address = peer_address("1.2.3.4", 18444, services=int(services))
    assert manager._passed_over(address, 0, now, feeler=False) is passed_over


@pytest.mark.parametrize("v1transport", [True, False])
def test_the_draw_does_not_pass_over_a_seed_or_a_v2_address(
    a_manager: AManagerFactory,
    v1transport: bool,  # noqa: FBT001
) -> None:
    """The seed exemption and `NODE_P2P_V2` hold with v1 off."""
    manager = a_manager(v2transport=True, v1transport=v1transport)
    for services in (SEEDS_SERVICE_FLAGS, FULL_NODE | _P2P_V2):
        address = peer_address("1.2.3.4", 18444, services=int(services))
        assert not manager._passed_over(address, 0, time.time(), feeler=False)


@pytest.mark.parametrize(
    ("v1transport", "popped"), [(False, ANCHOR), (True, "v1-only")]
)
def test_an_anchor_that_only_speaks_v1_is_passed_over_without_v1transport(
    a_manager: AManagerFactory,
    v1transport: bool,  # noqa: FBT001
    popped: Any,
) -> None:
    """`_pop_anchor` drops it for good, as it does any refused anchor."""
    manager = a_manager(v2transport=True, v1transport=v1transport)
    v1_only = peer_address("7.8.1.1", 18444, services=int(_NOT_V2_BUT_FULL))
    manager.anchors = [ANCHOR, v1_only]
    expected = v1_only if popped == "v1-only" else popped
    assert manager._pop_anchor({net_group(peer_address("7.7.2.2", 1))}) == expected


@pytest.mark.parametrize(
    ("v2transport", "v1transport", "services", "expected"),
    [
        (True, True, FULL_NODE, False),
        (True, True, FULL_NODE | _P2P_V2, True),
        # without v1 every dial is v2, a seed's included
        (True, False, FULL_NODE, True),
        (True, False, _NOT_V2_BUT_FULL, True),
        (False, True, FULL_NODE | _P2P_V2, False),
    ],
)
def test_every_dial_is_v2_without_v1transport(
    a_manager: AManagerFactory,
    v2transport: bool,  # noqa: FBT001
    v1transport: bool,  # noqa: FBT001
    services: ServiceFlags,
    expected: bool,  # noqa: FBT001
) -> None:
    """`_use_v2transport_for`, with v1 on as before and with it off."""
    manager = a_manager(v2transport=v2transport, v1transport=v1transport)
    address = peer_address("1.2.3.4", 18444, services=int(services))
    assert manager._use_v2transport_for(address) is expected


@pytest.mark.parametrize(("v1transport", "expected"), [(False, True), (True, False)])
def test_a_drawn_seed_is_dialled_with_v2_without_v1transport(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    v1transport: bool,  # noqa: FBT001
    expected: bool,  # noqa: FBT001
) -> None:
    """A fresh node's only addresses carry no `NODE_P2P_V2`, and are dialled."""
    drawn = peer_address("9.9.9.9", 18444, services=int(SEEDS_SERVICE_FLAGS))
    manager = a_manager(
        peer_db=a_peer_db_stub(random_address=lambda: drawn),
        v2transport=True,
        v1transport=v1transport,
    )
    made: list[dict[str, Any]] = []

    async def answers(address: NetworkAddressV2) -> bool:
        return True

    monkeypatch.setattr(manager_module, "dial", answers)
    monkeypatch.setattr(
        manager, "create_connection", lambda sock, address, **kw: made.append(kw)
    )
    asyncio.run(
        manager._dial_one_draw(
            set(), set(), manager_module._Outbound.NETWORK, count_failures=False
        )
    )
    assert [kw["use_v2transport"] for kw in made] == [expected]


def test_a_v2_attempt_is_not_retried_with_v1_without_v1transport(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal is logged in `net`; the slot is not held for a retry."""
    conn = a_conn(
        7,
        reconnect_v1=True,
        automatic=True,
        address=peer_address("1.2.3.4", 18444),
    )
    manager = a_manager([conn], v2transport=True, v1transport=False)
    logged, record = debug_recorder()
    monkeypatch.setattr(manager.logger, "log_debug", record)
    manager.remove_connection(7)
    assert not manager._reconnections
    assert manager._reserved_outbound.total() == 0
    assert conn.stopped == [True]
    assert logged == [
        (
            "net",
            "not retrying with v1 transport protocol for peer=7 (see -v1transport)",
        )
    ]


@pytest.mark.parametrize("v1transport", [True, False])
def test_an_accepted_connection_refuses_a_v1_peer_without_v1transport(
    a_manager: AManagerFactory,
    v1transport: bool,  # noqa: FBT001
) -> None:
    """`create_connection` passes `allow_v1` to the responder it builds."""
    port = get_random_port()
    manager = a_manager(port=port, v2transport=True, v1transport=v1transport)
    manager.start()
    try:
        wait_until_listening(manager)
        with socket.create_connection(("127.0.0.1", port)):
            wait_until(lambda: manager.pending_connections)
            (conn,) = manager.pending_connections.values()
            prefix = RegTest().magic + b"version\x00\x00\x00\x00\x00"
            transport = conn.transport
            if v1transport:
                transport.received_bytes(memoryview(prefix))
            else:
                with pytest.raises(V1PeerRefusedError):
                    transport.received_bytes(memoryview(prefix))
    finally:
        manager.stop()
        manager.join(timeout=10)


def test_the_loops_lookup_runs_on_a_daemon_thread(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1274: `loop.getaddrinfo` answers what `socket.getaddrinfo` does.

    A daemon thread does not hold the process open at exit, as the
    default executor's threads do.
    """
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
    seen: list[tuple[Any, bool]] = []

    def getaddrinfo(*args: object) -> list[Any]:
        seen.append((args, threading.current_thread().daemon))
        return answer

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    manager = a_manager()
    found = manager.loop.run_until_complete(
        manager.loop.getaddrinfo("host", 80, type=socket.SOCK_STREAM)
    )
    assert found == answer
    assert seen == [(("host", 80, 0, socket.SOCK_STREAM, 0, 0), True)]


def test_the_loops_lookup_raises_what_socket_getaddrinfo_raises(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1274: a failed lookup is `socket.gaierror` to the caller."""

    def getaddrinfo(*_: object) -> NoReturn:
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    manager = a_manager()
    with pytest.raises(socket.gaierror):
        manager.loop.run_until_complete(manager.loop.getaddrinfo("host", 80))


def test_a_lookup_answering_after_its_caller_is_cancelled_is_dropped(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1274: a lookup cannot be interrupted, so it may answer late.

    `stop` cancels every task, a lookup's included: its thread ends
    quietly, which pytest would fail on as an unhandled thread exception.
    """
    entered = threading.Event()
    release = threading.Event()

    def getaddrinfo(*_: object) -> list[Any]:
        entered.set()
        assert release.wait(timeout=30)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    manager = a_manager()
    loop = manager.loop

    async def ask_and_give_up() -> None:
        task = asyncio.ensure_future(loop.getaddrinfo("host", 80))
        while not entered.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    loop.run_until_complete(ask_and_give_up())
    (lookup,) = (t for t in threading.enumerate() if t.name == "getaddrinfo")
    release.set()
    lookup.join(timeout=10)
    assert not lookup.is_alive()


def a_counting_manager(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    conns: list[Any],
    *,
    max_connections: int = DEFAULT_MAX_PEER_CONNECTIONS,
    **attributes: Any,
) -> tuple[P2pManager, list[NetworkAddressV2]]:
    """Build a manager whose next pass dials `drawn` and records the dial."""
    dialled: list[NetworkAddressV2] = []

    async def records(address: NetworkAddressV2) -> None:
        dialled.append(address)

    monkeypatch.setattr(manager_module, "dial", records)
    peer_db = a_peer_db_stub(
        is_empty=False,
        random_address=lambda: a_full_node("5.6.7.8", 18444),
        **attributes,
    )
    manager = a_manager(conns, peer_db=peer_db, max_connections=max_connections)
    return manager, dialled


@pytest.mark.parametrize(
    ("addresses", "max_connections", "counts"),
    [
        pytest.param([], DEFAULT_MAX_PEER_CONNECTIONS, False, id="no-peer"),
        pytest.param(["11.1.0.1"], DEFAULT_MAX_PEER_CONNECTIONS, False, id="one-group"),
        pytest.param(
            ["11.1.0.1", "11.1.0.2"],
            DEFAULT_MAX_PEER_CONNECTIONS,
            False,
            id="two-peers-one-group",
        ),
        pytest.param(
            ["11.1.0.1", "12.2.0.1"],
            DEFAULT_MAX_PEER_CONNECTIONS,
            True,
            id="two-groups",
        ),
        pytest.param(["11.1.0.1"], 2, True, id="one-group-of-two-connections"),
    ],
)
def test_a_failed_attempt_is_counted_once_enough_groups_are_connected(
    a_manager: AManagerFactory,
    monkeypatch: pytest.MonkeyPatch,
    addresses: list[str],
    max_connections: int,
    *,
    counts: bool,
) -> None:
    """`ThreadOpenConnections`' `count_failures`: not while the node is offline.

    The groups of the outbound IPv4 and IPv6 peers, plus the peers on
    Tor, I2P and CJDNS, reach `min(m_max_automatic_connections - 1, 2)`.
    """
    conns = [
        a_conn(i, automatic=True, address=peer_address(ip, 18444))
        for i, ip in enumerate(addresses)
    ]
    manager, dialled = a_counting_manager(
        a_manager, monkeypatch, conns, max_connections=max_connections
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled
    assert cast("Any", manager.peer_db).counted == [counts]


def test_a_peer_on_a_privacy_network_counts_as_a_group_of_its_own(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core adds one to the count for each Tor, I2P or CJDNS peer."""
    onion = NetworkAddressV2(0, 0, BIP155Network.TORV3, b"\x11" * 32, 8333)
    conns = [
        a_conn(0, automatic=True, address=peer_address("11.1.0.1", 18444)),
        a_conn(1, automatic=True, address=onion),
    ]
    manager, _ = a_counting_manager(a_manager, monkeypatch, conns)
    asyncio.run(manager._maybe_dial_more_peers())
    assert cast("Any", manager.peer_db).counted == [True]


def test_a_feeler_does_not_hold_a_group_against_the_count(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A feeler and an addr-fetch connection are outside the groups counted."""
    conns = [
        a_conn(0, automatic=True, address=peer_address("11.1.0.1", 18444)),
        a_conn(1, automatic=True, feeler=True, address=peer_address("12.2.0.1", 1)),
        a_conn(2, addr_fetch=True, address=peer_address("13.3.0.1", 1)),
    ]
    manager, _ = a_counting_manager(a_manager, monkeypatch, conns)
    asyncio.run(manager._maybe_dial_more_peers())
    assert cast("Any", manager.peer_db).counted == [False]


def test_collisions_are_resolved_before_each_draw(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core calls `ResolveCollisions` once a pass has settled what to open."""
    manager, dialled = a_counting_manager(a_manager, monkeypatch, [])
    asyncio.run(manager._maybe_dial_more_peers())
    assert dialled
    assert len(cast("Any", manager.peer_db).resolved) == 1


def test_a_feeler_dials_the_old_entry_of_a_tried_collision(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`SelectTriedCollision` is asked first, and its address dialled."""
    old = a_full_node("9.9.9.9", 18444)
    new = a_full_node("5.6.7.8", 18444)
    manager, made = a_feeler_manager(
        a_manager, monkeypatch, new, select_tried_collision=lambda: old
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert list(tries_of(manager)) == [endpoint_key(old)]
    assert len(made) == 1


def test_a_feeler_marks_good_a_collision_it_is_connected_to(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Already connected: `Good` it, and draw from the new table instead."""
    old = a_full_node("9.9.9.9", 18444)
    new = a_full_node("5.6.7.8", 18444)
    marked: list[NetworkAddressV2] = []
    conns = automatic_conns(8, 2)
    conns[0].address = old
    manager, _ = a_feeler_manager(
        a_manager,
        monkeypatch,
        new,
        conns,
        select_tried_collision=lambda: old,
        add_active_address=marked.append,
    )
    asyncio.run(manager._maybe_dial_more_peers())
    assert marked == [old]
    assert list(tries_of(manager)) == [endpoint_key(new)]


def accept_on(manager: P2pManager, port: int, stack: ExitStack) -> Any:
    """Connect to the listener on `port` for real, and return what it made.

    The connection is held open until `stack` closes, and is the pending
    one `server` built, still in its handshake.
    """
    expected = manager.last_connection_id + 1
    stack.enter_context(
        closing(socket.create_connection(("127.0.0.1", port), timeout=20))
    )
    wait_until(lambda: expected in manager.pending_connections)
    return manager.pending_connections[expected]


def listening_manager(manager: P2pManager, stack: ExitStack) -> None:
    """Start `manager`, wait for its listeners, and stop it with `stack`."""
    manager.start()
    stack.callback(manager.join, timeout=10)
    stack.callback(manager.stop)
    wait_until_listening(manager)


def test_a_whitebind_listener_grants_its_peers_what_it_names(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: `ListenSocket::m_permissions`, which a plain listener lacks."""
    plain, white = get_random_port(), get_random_port()
    manager = a_manager(
        bind=[f"127.0.0.1:{plain}"], whitebind=[f"noban,addr@127.0.0.1:{white}"]
    )
    with ExitStack() as stack:
        listening_manager(manager, stack)
        granted = accept_on(manager, white, stack)
        assert (
            granted.permissions == NetPermissionFlags.NO_BAN | NetPermissionFlags.ADDR
        )
        assert accept_on(manager, plain, stack).permissions == NetPermissionFlags.NONE


def test_a_whitebind_naming_no_permission_grants_the_defaults(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: `Implicit` is resolved when a connection is accepted."""
    white = get_random_port()
    manager = a_manager(whitebind=[f"127.0.0.1:{white}"])
    with ExitStack() as stack:
        listening_manager(manager, stack)
        assert accept_on(manager, white, stack).permissions == (
            NetPermissionFlags.NO_BAN
            | NetPermissionFlags.RELAY
            | NetPermissionFlags.MEMPOOL
        )


def test_a_whitebind_grant_is_added_to_what_the_whitelist_grants(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: both are `AddFlag`ed onto one set."""
    white = get_random_port()
    manager = a_manager(whitebind=[f"download@127.0.0.1:{white}"])
    manager.whitelist = Whitelist.parse(["addr@127.0.0.1"])
    with ExitStack() as stack:
        listening_manager(manager, stack)
        assert accept_on(manager, white, stack).permissions == (
            NetPermissionFlags.DOWNLOAD | NetPermissionFlags.ADDR
        )


def test_a_whitebind_noban_peer_is_not_refused_where_banned(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: the ban check reads the permissions the listener grants."""
    white, plain = get_random_port(), get_random_port()
    manager = a_manager(
        bind=[f"127.0.0.1:{plain}"], whitebind=[f"noban@127.0.0.1:{white}"]
    )
    manager.ban_man.ban(a_subnet("127.0.0.1"))
    with ExitStack() as stack:
        listening_manager(manager, stack)
        accept_on(manager, white, stack)
        with closing(socket.create_connection(("127.0.0.1", plain), timeout=20)) as c:
            c.settimeout(20)
            assert c.recv(1) == b""
        assert len(manager.pending_connections) == 1


def test_bind_binds_a_whitebind_between_the_plain_and_the_onion_ones(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: `InitBinds` binds `vBinds`, `vWhiteBinds` and `onion_binds`."""
    plain, white, tagged = (get_random_port() for _ in range(3))
    manager = a_manager(
        bind=[f"127.0.0.1:{tagged}=onion", f"127.0.0.1:{plain}"],
        whitebind=[f"relay@127.0.0.1:{white}"],
    )
    sockets = manager._bind()
    try:
        assert [s.getsockname()[1] for s in sockets] == [plain, white, tagged]
        assert [manager._listener_permissions.get(s) for s in sockets] == [
            None,
            NetPermissionFlags.RELAY,
            None,
        ]
        assert manager._onion_binds == {(IPv4Address("127.0.0.1"), tagged)}
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_a_whitebind_alone_is_bound_beside_the_default_onion_listener(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: `bind_on_any` is false, and no `-bind` leaves the onion one."""
    port, white = get_random_port(), get_random_port()
    manager = a_manager(port=port, whitebind=[f"127.0.0.1:{white}"])
    sockets = manager._bind()
    try:
        assert [s.getsockname()[:2] for s in sockets] == [
            ("127.0.0.1", white),
            ("127.0.0.1", port + 1),
        ]
        assert manager._onion_binds == {(IPv4Address("127.0.0.1"), port + 1)}
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_a_bind_beside_a_whitebind_leaves_no_default_onion_listener(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: `AppInitMain` adds the onion listener where no `-bind` is."""
    port, plain, white = (get_random_port() for _ in range(3))
    manager = a_manager(
        port=port, bind=[f"127.0.0.1:{plain}"], whitebind=[f"127.0.0.1:{white}"]
    )
    sockets = manager._bind()
    try:
        assert [s.getsockname()[1] for s in sockets] == [plain, white]
        assert manager._onion_binds == set()
    finally:
        for server_socket in sockets:
            server_socket.close()


def test_a_failed_whitebind_ends_the_bind_and_closes_the_rest(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: a `-whitebind` is `BF_REPORT_ERROR`: none is optional."""
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    plain = get_random_port()
    manager = a_manager(
        bind=[f"127.0.0.1:{plain}"],
        whitebind=[f"127.0.0.1:{taken.getsockname()[1]}"],
    )
    try:
        with pytest.raises(OSError, match=r"Unable to bind to 127\.0\.0\.1"):
            manager._bind()
        assert not manager.listening.is_set()
        # the plain listener was closed, so its port is free again
        with closing(socket.socket()) as again:
            again.bind(("127.0.0.1", plain))
    finally:
        taken.close()


def test_run_with_whitebind_discovers_nothing(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1625: no `Discover()` under a `-whitebind` of one address."""
    monkeypatch.setattr(
        manager_module, "local_addresses", lambda: [ip_address("1.2.3.4")]
    )
    manager = a_manager(whitebind=[f"127.0.0.1:{get_random_port()}"])
    try:
        assert manager.start_listener()
        wait_until(manager.loop.is_running)
        assert manager.local_addresses == frozenset()
    finally:
        manager.stop()
        manager.join(timeout=10)


@pytest.mark.parametrize("discover", [True, False])
def test_a_whitebind_address_is_a_local_one_unless_it_grants_noban(
    a_manager: AManagerFactory, monkeypatch: pytest.MonkeyPatch, *, discover: bool
) -> None:
    """ISS 1625: `Bind` calls `AddLocal` for a listener holding no `noban`.

    A value naming no permission is one: it is granted `noban` later.
    """
    manager = a_manager(
        port=1,
        whitebind=[
            "8.8.8.8:5",
            "noban@8.8.4.4:6",
            "relay@1.1.1.1:7",
            "all@1.0.0.1:8",
        ],
        discover=discover,
    )
    monkeypatch.setattr(manager, "_bind_one", lambda *_: socket.socket())
    for server_socket in manager._bind():
        server_socket.close()
    held = {"8.8.8.8", "1.1.1.1"} if discover else set()
    assert manager.local_addresses == {host_key(peer_address(h, 0)) for h in held}
    assert {i.score for i in manager.local_snapshot().values()} == (
        {LOCAL_BIND} if discover else set()
    )


def test_the_listen_port_is_the_first_whitebind_that_grants_no_noban(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: `GetListenPort` reads `-whitebind` after `-bind`."""
    manager = a_manager(port=1, whitebind=["noban@127.0.0.1:2", "download@127.0.0.1:3"])
    assert manager._listen_port() == 3
    beside_bind = a_manager(port=1, bind=["127.0.0.1:9"], whitebind=["127.0.0.1:3"])
    assert beside_bind._listen_port() == 9


def test_a_manager_whose_whitebind_is_refused_ends_like_a_failed_bind(
    a_manager: AManagerFactory,
) -> None:
    """ISS 1625: a hand-made `Config` can carry a `-whitebind` `cli` refuses."""
    manager = a_manager(whitebind=["127.0.0.1"])
    assert not manager.start_listener()
    wait_until(lambda: not manager.is_alive())
    assert manager.bind_error == "Need to specify a port with -whitebind: '127.0.0.1'"
