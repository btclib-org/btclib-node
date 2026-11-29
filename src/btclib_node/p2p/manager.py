# Copyright (c) The btclib developers
# Distributed under the MIT software license, see the accompanying
# LICENSE file or https://opensource.org/license/mit for the full text.

"""`P2pManager`, the thread listening for and dialing peer connections.

Runs its own asyncio loop -- `manage_connections` accepts inbound
sockets, dials outbound ones from `PeerDB`, and prunes an idle or
handshake-stuck `Connection` -- and hands finished messages back to
`Node`'s own thread through `messages` and `handshake_messages`. A
coroutine enters this loop only through `run_coroutine_threadsafe`;
`Node`'s own thread calls this class's plain methods, such as `verack`'s
own `promote_connection`, directly.
"""

import asyncio
import enum
import errno
import math
import secrets
import socket
import sys
import threading
import time
from collections import Counter, deque
from concurrent.futures import CancelledError, Future, InvalidStateError
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import TYPE_CHECKING, Any, cast, override

from btclib.p2p.address import Addr, ServiceFlags
from btclib.p2p.addrv2 import (
    AddrV2,
    BIP155Network,
    addr_entry,
    can_addrv1,
    network_address,
)

from btclib_node import clock
from btclib_node.config import (
    MAX_ADDNODE_CONNECTIONS,
    BindAddress,
    WhitebindAddress,
    default_onion_bind,
    listen_port,
    lookup_host_port,
    lookup_service,
    masked_address,
    masked_permissioned_address,
    parse_bind,
    parse_whitebind,
    service_text,
)
from btclib_node.constants import CLIENT_NAME, P2pConnStatus
from btclib_node.p2p.address import (
    BAD_PORTS,
    RECENT_TRY_SECONDS,
    SEEDS_SERVICE_FLAGS,
    PeerDB,
    can_connect,
    dial,
    endpoint_key,
    fixed_seed_addresses,
    host_key,
    internal_source,
    ip_and_port,
    peer_address,
    service_key,
    sockaddr_scope,
)
from btclib_node.p2p.addrrelay import is_relayable, relay_destinations
from btclib_node.p2p.anchors import (
    ANCHORS_DATABASE_FILENAME,
    MAX_BLOCK_RELAY_ONLY_ANCHORS,
    dump_anchors,
    read_anchors,
)
from btclib_node.p2p.banman import (
    DUMP_BANS_INTERVAL,
    BanMan,
    Host,
    SpecialAddress,
    Subnet,
    is_valid_host,
    lookup_host,
)
from btclib_node.p2p.callbacks import has_all_desirable_services
from btclib_node.p2p.connection import Connection, local_services
from btclib_node.p2p.eviction import (
    NETWORK_OF_ID,
    EvictionCandidate,
    Network,
    get_network,
    is_internal,
    is_local,
    is_routable,
    is_valid,
    keyed_net_group,
    net_group,
    select_node_to_evict,
)
from btclib_node.p2p.netif import local_addresses
from btclib_node.p2p.permissions import NetPermissionFlags, Whitelist
from btclib_node.p2p.selfannounce import (
    LOCAL_BIND,
    LOCAL_IF,
    LOCAL_MANUAL,
    LocalService,
    address_for_peer,
    host_record,
)
from btclib_node.p2p.transport import TransportProtocolType
from btclib_node.rolling_bloom import RollingBloomFilter

if TYPE_CHECKING:
    from btclib.p2p.addrv2 import NetworkAddressV2
    from btclib.p2p.payload import Payload
    from btclib.tx.tx import Tx as BtclibTx

    from btclib_node import Node

__all__ = [
    "IPV6_PROTECTION_LEVEL",
    "PROTECTION_LEVEL_UNRESTRICTED",
    "P2pManager",
    "network_error_string",
    "reaches",
    "socket_address",
]

# The Windows option, and its value, that both listeners set on an IPv6
# socket before `bind`, as Core's `CConnman::BindListenPort`
# (`src/net.cpp`) and `HTTPServer::BindAndStartListening`
# (`src/httpserver.cpp`) do, at bitcoin/bitcoin@f0de87f040, the v32.1
# tag. CPython's `socket` names neither (`Modules/socketmodule.c` at
# CPython v3.14.0), so the numbers are the Windows SDK's `ws2ipdef.h`
# (10.0.28000.0). This level takes connections from anywhere, Teredo's
# NAT traversal included, where the host firewall allows them
# (https://learn.microsoft.com/en-us/windows/win32/winsock/ipv6-protection-level).
IPV6_PROTECTION_LEVEL = 23
PROTECTION_LEVEL_UNRESTRICTED = 10

# What `accept` fails with where no descriptor is left, for this process
# or for the system. A connection the kernel leaves queued makes the next
# accept fail at once too. Core logs each failure at info and tries again
# on its loop's next pass (`CConnman::AcceptConnection`, `src/net.cpp`,
# at bitcoin/bitcoin@f0de87f040, the v32.1 tag), a pass that can come at
# once while the listening socket stays readable. `_ACCEPT_RETRY_DELAY` is
# the seconds `_accept_loop` waits instead, a departure so that it does
# not spin this manager's loop (btclib-org/btclib-node#1961).
_OUT_OF_DESCRIPTORS = frozenset((errno.EMFILE, errno.ENFILE))
_ACCEPT_RETRY_DELAY = 0.1

# How often `manage_connections`' own loop calls `_maybe_dial_more_peers`,
# the "draw a candidate and dial it" arm of Core's `ThreadOpenConnections`
# (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag):
# `m_interrupt_net->sleep_for(500ms)`, once a pass, ahead of the draw.
# `_open_addr_fetches`'s own `_MANUAL_STEP` sleep already matches that
# same function's `ProcessAddrFetch` arm at this cadence
# (btclib-org/btclib-node#1366); this is the other arm's, gated inside
# `manage_connections`'s faster loop rather than pulled into a loop of
# its own, since `_maybe_dial_more_peers` is what dozens of unit tests
# call directly and a loop of its own would give it nothing they need.
# btclib-org/btclib-node#1379
_AUTOMATIC_DIAL_INTERVAL = 0.5

# How long after connecting a connection is spared every inactivity check:
# Core's `DEFAULT_PEER_CONNECT_TIMEOUT` (`src/net.h`,
# at bitcoin/bitcoin@f0de87f040, the v32.1 tag), the timeout
# `_inactivity_checks_due` reads. Past it `CConnman::InactivityCheck`
# drops a connection not yet `fSuccessfullyConnected`, whatever it has
# sent, and `_keep_alive` judges the others. This node has no
# `-peertimeout` to set it.
_PEER_CONNECT_TIMEOUT = 60

# Core's `PING_INTERVAL` (`src/net_processing.cpp`) and `TIMEOUT_INTERVAL`
# (`src/net.h`), at bitcoin/bitcoin@f0de87f040, the v32.1 tag, in
# seconds: the wait before a connection with no ping outstanding is sent
# one, and the silence, or the delay of a `pong`, that drops it.
# `_keep_alive` applies them, and drops a peer paused that long too, each
# drop only once `_PEER_CONNECT_TIMEOUT` has passed.
#
# bitcoin/bitcoin#36080, which keeps a peer that owes a pong while it is
# serving a block this node asked for, is not
# at bitcoin/bitcoin@f0de87f040, the v32.1 tag, and is not here.
_PING_INTERVAL = 120
_TIMEOUT_INTERVAL = 1200

# The two loops Core dials `-connect` and `-addnode` from, each its own
# thread (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag),
# and `_open_connect_peers`/`_open_added_peers` below each their own
# task (btclib-org/btclib-node#1316). `ThreadOpenConnections`'s own
# `-connect` arm is an uncapped `for (int64_t nLoop = 0;; nLoop++)`
# loop redialling every named peer in turn, `_MANUAL_STEP` times
# `min(nLoop, _CONNECT_MAX_STEPS)` after each address and one more
# `_MANUAL_STEP` after the whole list. `ThreadOpenAddedConnections` is a
# `while (true)` loop over `GetAddedNodeInfo(include_connected=false)`
# -- the "already connected, skip it" filter `_open_added_peers` below
# reproduces with `_held_addr_names` -- redialling every not-yet-connected
# added peer `_MANUAL_STEP` apart while a `semAddnode` grant is free,
# then sleeping `_ADDNODE_RETRY_TRIED` where it dialled any and
# `_ADDNODE_RETRY_IDLE` where it dialled none.
# `config.MAX_ADDNODE_CONNECTIONS` is the grants `semAddnode` holds; an
# added peer counts as holding one for as long as its own endpoint is
# held, where Core moves the grant into the connection it made.
_MANUAL_STEP = 0.5
_CONNECT_MAX_STEPS = 10
_ADDNODE_RETRY_TRIED = 60.0
_ADDNODE_RETRY_IDLE = 2.0

# The outbound slots Core reserves out of `-maxconnections` before
# inbound peers get the rest: `MAX_OUTBOUND_FULL_RELAY_CONNECTIONS`,
# `MAX_BLOCK_RELAY_ONLY_CONNECTIONS` and `MAX_FEELER_CONNECTIONS`
# (`src/net.h`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag), so that a
# peer finds as many inbound slots here as in a Core node given the same
# `-maxconnections`.
_MAX_OUTBOUND_FULL_RELAY_CONNECTIONS = 8
_MAX_BLOCK_RELAY_ONLY_CONNECTIONS = 2
_MAX_FEELER_CONNECTIONS = 1

# How long `_maybe_add_fixed_seeds` gives DNS seeding and `-addnode` to
# fill the table before falling back on the chain's fixed seeds: Core's
# `start + std::chrono::minutes{1}` in `ThreadOpenConnections`
# (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
_FIXED_SEEDS_DELAY = 60

# How often `_maybe_add_fixed_seeds` looks, at most: once per pass of
# `ThreadOpenConnections`, which sleeps 500ms (same sha). Core's
# `addrman.Size(net)` is a counter, and `PeerDB.holds_network` is a walk
# of both tables, so this loop's own 100ms would walk them five times as
# often for nothing.
_FIXED_SEEDS_CHECK_INTERVAL = 0.5

# Core's `SEED_OUTBOUND_CONNECTION_THRESHOLD`
# (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag):
# `_maybe_add_seednode` keeps queuing `-seednode` values while fewer
# full-relay peers than this are held, and `_wait_for_seednode_peers`
# and `_dns_address_seed` below each end a wait of their own early once
# this many are.
_SEED_OUTBOUND_CONNECTION_THRESHOLD = 2

# Core's `ADD_NEXT_SEEDNODE` (`src/net.cpp`, same sha): how long
# `_maybe_add_seednode` waits between two `-seednode` values, in
# seconds.
_ADD_SEEDNODE_INTERVAL = 10

# `ThreadDNSAddressSeed`'s own wait for `-seednode`, ahead of the DNS
# seeds (`src/net.cpp`, same sha, btclib-org/btclib-node#1461): thirty
# seconds, "so this does not become a race against fixedseeds (which
# triggers after 1 min)", Core's own comment there, polled every half
# second (`sleep_for(500ms)`).
_SEEDNODE_TIMEOUT = 30
_SEEDNODE_POLL_INTERVAL = 0.5

# The networks Core reaches by default, which are this node's two:
# `g_reachable_nets` loses Tor, I2P and CJDNS in `AppInitMain` where no
# proxy, SAM bridge or `-cjdnsreachable` is given (`src/init.cpp`, same
# sha), and `dial` opens a socket for IPv4 and IPv6 alone.
_REACHABLE_NETWORKS = (BIP155Network.IPV4, BIP155Network.IPV6)


def reaches(network: Network) -> bool:
    """Whether this node reaches `network`, `g_reachable_nets.Contains`."""
    return any(NETWORK_OF_ID[reached] == network for reached in _REACHABLE_NETWORKS)


# Core's `AVG_LOCAL_ADDRESS_BROADCAST_INTERVAL` (`src/net_processing.cpp`,
# same sha): the mean wait between two self-announcements to one peer.
_LOCAL_ADDR_INTERVAL = 24 * 3600

# Core's `AVG_ADDRESS_BROADCAST_INTERVAL` (same file and sha): the mean
# wait between two sends of queued addresses to one peer.
_ADDR_BROADCAST_INTERVAL = 30

# How many addresses `_maybe_dial_more_peers` draws in one pass before
# giving up until the next: `ThreadOpenConnections`'s `nTries > 100`
# (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
_MAX_DRAWS_PER_PASS = 100

# `ThreadOpenConnections`' own thresholds, as the constant above: a draw
# tried less than `RECENT_TRY_SECONDS` ago is passed over while fewer
# than 30 draws have been made, and one on a port `_BAD_PORTS` holds
# while fewer than 50 have.
_RECENT_TRY_DRAWS = 30
_BAD_PORT_DRAWS = 50

# `AddedNodesContain`'s bound: with this many `-addnode` values or more
# it answers no for every address (`src/net.cpp`, same sha).
_ADDED_NODES_BOUND = 24

# `Lookup`'s own `nMaxSolutions` argument, as `ConnectNode` calls it for
# a `pszDest` (`src/net.cpp:413`, at bitcoin/bitcoin@f0de87f040, the
# v32.1 tag): `LookupIntern` (`src/netbase.cpp:144-168`, same sha) stops
# collecting once this many resolved answers have cleared its own
# `IsInternal` filter, whatever the resolver answered with past that
# point, and before `ConnectNode` ever shuffles or dials any of them.
# `async_connect_host` below applies the two in that same order and no
# other: `is_internal` filters before this cap counts, exactly what
# `LookupIntern` filters before its own count, and `is_valid`'s broader
# refusal still runs after, unchanged, on the shuffled, capped list --
# an answer neither internal nor otherwise invalid, past the 256th
# non-internal one, is what this cap alone drops
# (btclib-org/btclib-node#1466).
_MAX_RESOLVED_ADDRESSES = 256

# Core's `EXTRA_BLOCK_RELAY_ONLY_PEER_INTERVAL` (`src/net.h`, same sha):
# the mean of the exponential draw between two extra block-relay-only
# peers, in seconds.
_EXTRA_BLOCK_RELAY_ONLY_PEER_INTERVAL = 5 * 60

# Core's `EXTRA_NETWORK_PEER_INTERVAL` (`src/net.cpp`, same sha): the
# mean of the exponential draw between two extra peers dialled for a
# network none of the outbound peers is on, in seconds.
_EXTRA_NETWORK_PEER_INTERVAL = 5 * 60

# Core's `FEELER_INTERVAL` (`src/net.h`) and `FEELER_SLEEP_WINDOW`
# (`src/net.cpp`), same sha: the mean of the exponential draw between two
# feelers, and the window of the uniform wait before one is dialled, in
# seconds.
_FEELER_INTERVAL = 2 * 60
_FEELER_SLEEP_WINDOW = 1.0

# Core's `10 * AVG_ADDRESS_BROADCAST_INTERVAL` (`src/net_processing.cpp`,
# same sha), 30 seconds being the interval: how long an addr-fetch
# connection is kept, from `Connection.connected_time`, before
# `_prune_stale_connections` drops it whether or not it ever answered.
_ADDR_FETCH_TIMEOUT = 10 * 30

# `ThreadDNSAddressSeed`'s own DNS-seed schedule (`src/net.cpp`,
# at bitcoin/bitcoin@f0de87f040, the v32.1 tag), past
# `_wait_for_seednode_peers`'s own `-seednode` wait above: a batch of
# this many seeds is asked before the next wait, and a wait ends early
# once `_SEED_OUTBOUND_CONNECTION_THRESHOLD` above (Core's own constant
# of that name, shared with `_maybe_add_seednode` and
# `_wait_for_seednode_peers`) full-relay outbound peers are past the
# handshake.
_DNS_SEEDS_TO_QUERY_AT_ONCE = 3
# `DNSSEEDS_DELAY_FEW_PEERS`, `DNSSEEDS_DELAY_MANY_PEERS` and
# `DNSSEEDS_DELAY_PEER_THRESHOLD`, same sha: the wait between two
# batches, 11 seconds under this many addresses in `peer_db`, 5 minutes
# from it up, slept in `_DNS_SEEDS_DELAY_FEW_PEERS`-second steps so a
# wait of the longer length still ends as soon as enough peers answer.
_DNS_SEEDS_DELAY_FEW_PEERS = 11
_DNS_SEEDS_DELAY_MANY_PEERS = 5 * 60
_DNS_SEEDS_DELAY_PEER_THRESHOLD = 1000


class _Outbound(enum.Enum):
    """The automatic connection kinds `ThreadOpenConnections` opens."""

    FULL_RELAY = enum.auto()
    BLOCK_RELAY = enum.auto()
    FEELER = enum.auto()
    # a `BLOCK_RELAY` dial Core makes with its `anchor` flag set
    ANCHOR = enum.auto()
    # an `OUTBOUND_FULL_RELAY` dial Core makes with `preferred_net` set
    NETWORK = enum.auto()


@dataclass(frozen=True)
class _Reconnection:
    """What a v1 retry needs of the connection it replaces.

    Core's `ReconnectionInfo` (`src/net.h`, at bitcoin/bitcoin@f0de87f040,
    the v32.1 tag). `holds_slot` says the dropped connection held an
    outbound slot, which `_reserved_outbound` keeps under
    `connection_type` until the retry concludes: Core's `grant`, moved
    to the entry.
    """

    address: NetworkAddressV2
    addr_name: str | None
    automatic: bool
    block_relay: bool
    feeler: bool
    addr_fetch: bool
    holds_slot: bool
    connection_type: str | None


def _outbound_type_counts(automatic: list[Connection]) -> tuple[int, int]:
    """Return how many of `automatic` are full-relay and block-relay-only.

    Every automatic connection that is neither block-relay-only, a
    feeler nor an addr-fetch is full-relay, as Core's
    `ConnectionType::OUTBOUND_FULL_RELAY` is.
    """
    block_relay = sum(conn.block_relay for conn in automatic)
    feelers = sum(conn.feeler for conn in automatic)
    addr_fetches = sum(conn.addr_fetch for conn in automatic)
    return len(automatic) - block_relay - feelers - addr_fetches, block_relay


def _may_have_useful_address_db(address: NetworkAddressV2) -> bool:
    """Core's `MayHaveUsefulAddressDB`, of `address`'s own services."""
    return bool(
        address.services
        & (ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_NETWORK_LIMITED)
    )


def _legacy_ipv6(ip: str) -> IPv6Address:
    """Return the sixteen octets Core's `CNetAddr` reads a resolved `ip` as.

    `eviction.is_valid` reads an address in this shape -- an IPv4 one
    mapped, as `SetLegacyIPv6` maps it -- and `async_connect_host`
    (below) is the only caller resolving a bare hostname rather than
    reading a BIP155 record that already carries one.
    """
    parsed = ip_address(ip)
    if isinstance(parsed, IPv6Address):
        return parsed
    return IPv6Address(b"\0" * 10 + b"\xff\xff" + parsed.packed)


def _exponential_delay(mean: float) -> float:
    """Core's `rand_exp_duration`: an exponential draw of mean `mean`.

    Off `secrets`' generator, as every other draw a peer is meant not to
    predict is in this tree.
    """
    return secrets.SystemRandom().expovariate(1 / mean)


def _inactivity_checks_due(conn: Connection, now: float) -> bool:
    """Whether `_PEER_CONNECT_TIMEOUT` has passed since `conn` connected.

    `CConnman::ShouldRunInactivityChecks` (`src/net.cpp`,
    at bitcoin/bitcoin@f0de87f040, the v32.1 tag): `m_connected` plus the
    timeout is before `now`, both read off `NodeClock`, the mockable clock,
    as `connected_time` and the `now` of `manage_connections` are read off
    `clock.now`. Until then `_keep_alive` drops no peer, and
    `_prune_stale_connections` drops a pending connection only where it has
    closed. So a peer connected under `_PEER_CONNECT_TIMEOUT` ago, whose
    `last_receive` was stamped under a mock time set back, is not judged on
    it the moment the clock is released. An older peer is, as in Core.
    """
    return conn.connected_time + _PEER_CONNECT_TIMEOUT < now


def network_error_string(error: OSError) -> str:
    """Core's `NetworkErrorString` of a failed socket call: text, then number.

    Core's `"%s (%d)"` carries `SysErrorString`'s errno off Windows and
    `Win32ErrorString`'s Winsock code on it (`src/util/sock.cpp:433-441`,
    `src/util/syserror.cpp:18-51`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag). CPython keeps that code as `winerror` on what a socket call raises
    there (`set_error`, `Modules/socketmodule.c` at CPython v3.14.0) and
    renumbers a few of them in `errno`, `WSAEACCES` 10013 becoming 13
    (`PC/errmap.h`), so `winerror` is the number read where it is set.

    The text is not Core's to the byte on Windows: CPython strips trailing
    whitespace and periods off `FormatMessageW`'s text before this sees it
    (`Python/errors.c`), where Core's `Win32ErrorString` prints the buffer
    `FormatMessageA` fills without stripping it.
    """
    return f"{error.strerror} ({getattr(error, 'winerror', None) or error.errno})"


def socket_address(
    host: IPv4Address | IPv6Address, port: int
) -> tuple[str, int] | tuple[str, int, int, int]:
    """Return the address `bind` takes for `host`, an IPv6 one with its scope.

    The scope is numeric, as `lookup_host` writes it: a name such as
    `en0` raises `ValueError`.

    CPython reads a scope written after `%` in a 2-tuple's host as 0, so
    `fe80::1%1` binds only as a 4-tuple naming scope 1. Core's
    `CService::GetSockAddr` sets `sin6_scope_id` the same way
    (`src/netaddress.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
    """
    if isinstance(host, IPv4Address):
        return str(host), port
    return str(host).partition("%")[0], port, 0, int(host.scope_id or 0)


async def _getaddrinfo(  # noqa: PLR0913
    loop: asyncio.AbstractEventLoop,
    host: bytes | str | None,
    port: bytes | str | int | None,
    *,
    family: int = 0,
    type: int = 0,  # noqa: A002
    proto: int = 0,
    flags: int = 0,
) -> list[Any]:
    """Answer `loop.getaddrinfo`, looked up on a daemon thread of its own.

    asyncio looks up in the loop's default executor, whose threads are
    not daemons: `concurrent.futures` joins them before the interpreter
    exits, and a lookup cannot be interrupted, so a slow resolver keeps a
    stopped node's process alive until it answers (issue #1274). A daemon
    thread is not waited for.
    """
    lookup: Future[list[Any]] = Future()

    def run() -> None:
        # a lookup cancelled while it ran has no one left to tell
        with suppress(InvalidStateError):
            try:
                lookup.set_result(
                    socket.getaddrinfo(host, port, family, type, proto, flags)
                )
            except Exception as error:  # noqa: BLE001
                lookup.set_exception(error)

    threading.Thread(target=run, name="getaddrinfo", daemon=True).start()
    return await asyncio.wrap_future(lookup, loop=loop)


class P2pManager(threading.Thread):
    """The thread listening for and dialling peer connections.

    The module docstring above is where its own loop, its two message
    queues and the boundary with `Node`'s thread are argued;
    `connections`/`pending_connections` and the lock that guards moving
    a connection between them are this class's own state for that.
    """

    # PLR0915 (too many statements) counts one assignment per piece of
    # this manager's own state, each set once here and argued beside it;
    # that grows with every table the manager keeps, as `Config.__init__`'s
    # own exemption argues for its fields, not with a body that wants
    # splitting.
    def __init__(  # noqa: PLR0915
        self,
        node: Node,
        port: int | None,
        peer_db: PeerDB,
        ban_man: BanMan | None = None,
    ) -> None:
        """Set up empty connection tables and queues, and a fresh event loop.

        `ban_man` `None` is a ban list kept in memory only.
        """
        super().__init__()
        self.node = node
        self.logger = node.logger
        self.port = port
        self.peer_db = peer_db
        self.ban_man = ban_man if ban_man is not None else BanMan(None, node.logger)
        # Core's `vWhitelistedRangeIncoming` and `vWhitelistedRangeOutgoing`:
        # `Node.run` sets it from `-whitelist` before the listener starts
        self.whitelist = Whitelist()
        # Core's scheduler first dumps the ban list one interval after
        # start (`src/init.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
        # tag)
        self._last_ban_dump = time.monotonic()
        # Core's own `-connect`: dial only the peers it names, with DNS
        # seeding and every automatically-drawn outbound connection off
        # (`connOptions.m_use_addrman_outgoing = false`, `src/init.cpp`
        # `InitParameterInteraction`, at bitcoin/bitcoin@f0de87f040, the
        # v32.1 tag). `node.config.connect_given`, not
        # `node.config.connect`'s own truthiness: the two disagree under
        # `-connect=0`, which is still the `-connect` arm even though it
        # dials nobody (`Config`'s own field comment). Read once here
        # rather than at each call site below, so a `Config` a caller
        # mutates after building this manager cannot change which arm
        # `run` and `_maybe_dial_more_peers` take mid-flight.
        self.use_addrman_outgoing = not node.config.connect_given
        # Core's own `-listen`, read the same way and for the same
        # reason: whether `_bind` below runs at all, decided once here
        # rather than reread from a `Config` a caller could still
        # mutate underneath `run`.
        self.listen = node.config.listen
        # Core's own `-discover`, read the same way and for the same
        # reason: whether `_discover` below runs at all, independent of
        # `self.listen` (btclib-org/btclib-node#1330's own "Expected").
        self.discover = node.config.discover
        # Core's `-bind`, `-whitebind` and `-externalip`, as given and read
        # the same way: `_bind` and `_add_externalip` parse them when `run`
        # starts
        self.bind = node.config.bind
        self.whitebind = node.config.whitebind
        self.externalip = node.config.externalip
        # Core's own `fNetworkActive` (`src/net.h`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag), always true at
        # construction there (`CConnman`'s own constructor passes
        # `network_active=true`), and flipped only by the
        # `setnetworkactive` RPC (`set_network_active` below). Read at
        # every dial and accept site the same way `fNetworkActive` gates
        # `OpenNetworkConnection` and `CreateNodeFromAcceptedSocket`
        # there.
        self.network_active = True
        # Core's own division of `-maxconnections`, `CConnman::Init`
        # (`src/net.h`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag): the
        # outbound slots above come off the top, capped by the total
        # itself, and inbound peers get what is left.
        # `max_outbound_full_relay` and `max_outbound_block_relay` are
        # Core's `m_max_outbound_full_relay` and
        # `m_max_outbound_block_relay`, the targets `ThreadOpenConnections`
        # dials each kind up to, and `_maybe_dial_more_peers` is the one
        # dial held to them: `async_connect`, the `-connect`/`-addnode`
        # route, reads no bound, as Core's manual connections take no
        # `semOutbound` grant. Read once, for the same reason as the two
        # fields above.
        max_connections = node.config.max_connections
        full_relay = min(_MAX_OUTBOUND_FULL_RELAY_CONNECTIONS, max_connections)
        block_relay = min(
            _MAX_BLOCK_RELAY_ONLY_CONNECTIONS, max_connections - full_relay
        )
        automatic_outbound = full_relay + block_relay + _MAX_FEELER_CONNECTIONS
        self.max_inbound = max(0, max_connections - automatic_outbound)
        # Core's `m_max_inbound_full_relay` (`src/net.h`,
        # at bitcoin/bitcoin@f0de87f040 -- v32.1, the release
        # `integration-bitcoind.yml` pins): the inbound slots
        # transaction-relaying peers may hold, which
        # `evict_tx_peer_if_full` holds them to.
        self.max_inbound_full_relay = max(
            0, int(node.config.inbound_relay_percent / 100.0 * self.max_inbound)
        )
        self.max_outbound_full_relay = full_relay
        # The size of Core's `semOutbound`,
        # `min(m_max_automatic_outbound, m_max_automatic_connections)`
        # (`src/net.cpp`, same sha): what `ThreadOpenConnections` holds
        # a grant of before its fixed-seed step, whichever kind of
        # automatic connection it goes on to open. Every automatic
        # outbound connection counts against it, `_automatic_outbound`
        # below being the one place they are gathered.
        self.max_automatic_outbound = min(automatic_outbound, max_connections)
        self.max_outbound_block_relay = block_relay
        # Core's `m_max_automatic_connections`, `-maxconnections`
        self._max_automatic_connections = max_connections
        self._init_outbound_timers()
        # Core's `m_anchors`, which `run` reads from `anchors.dat` and
        # each anchor dial pops from the back, and its
        # `fAddressesInitialized`, which `run` sets once past the bind
        # and `stop` reads before dumping the anchors back.
        # `m_anchors_mutex` guards it: `set_network_active` replaces it
        # on `Node`'s thread, an anchor dial pops it on this manager's
        # loop. Never held with `_connections_lock`.
        self.anchors: list[NetworkAddressV2] = []
        self._anchors_lock = threading.Lock()
        self._anchors_path = node.data_dir / ANCHORS_DATABASE_FILENAME
        self._addresses_initialized = False
        # Core's own `-dnsseed`, `Config.dnsseed` having taken its
        # soft-set: whether `run` schedules the lookup.
        self.use_dns_seed = node.config.dnsseed
        # Core's own `-forcednsseed`: `_dns_address_seed` skips its wait
        # and asks every seed at once regardless of what `peer_db`
        # already holds.
        self.force_dns_seed = node.config.forcednsseed
        # Core's `-fixedseeds`, `DEFAULT_FIXEDSEEDS` being true; cleared
        # once the seeds are added, as `ThreadOpenConnections` clears
        # `add_fixed_seeds`.
        self.add_fixed_seeds = node.config.fixed_seeds
        # Core's own `-seednode`, `ThreadOpenConnections`'s `seed_nodes`
        # (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag):
        # `_maybe_add_seednode` below pops from the back, as Core's own
        # `SpanPopBack` does, queuing each onto `_addr_fetches` for
        # `_process_addr_fetch` to dial. `use_seednodes` is Core's own
        # `const bool`, fixed for this manager's life even once the list
        # is drained, which is why it is kept apart from `_seednodes`
        # itself. Each paired with the chain's own port, `_addr_fetches`'
        # own second element, and each as given rather than split --
        # `config.seednode_args`, not `config.seednode`, so a spec naming
        # its own port reaches `async_connect_host` and `addr_name` whole
        # (btclib-org/btclib-node#1493).
        self._seednodes: list[tuple[str, int]] = [
            (spec, node.chain.port) for spec in node.config.seednode_args
        ]
        self.use_seednodes = bool(self._seednodes)
        # `_seednode_addr_fetch_due` and `_next_seednode_at` are set by
        # `_arm_dial_loop` below, not here: both are Core's own
        # `seed_node_timer = NodeClock::now()`, set when
        # `ThreadOpenConnections` -- the dial loop -- starts, not at
        # construction, the same reasoning `_dial_start` is re-anchored
        # there for (btclib-org/btclib-node#1192).
        self._seednode_addr_fetch_due = False
        self._next_seednode_at = 0.0
        # Core's `start`, reset when `manage_connections` begins.
        self._dial_start = clock.now()
        self._next_fixed_seeds_check = 0.0

        # `-connect`, each exactly as given -- a hostname included, and a
        # port left on a spec that names one -- unresolved and unsplit
        # until `_open_connect_peers` below dials one: what that loop
        # dials, once `Node.run`'s own one-shot dial (`__init__.py`,
        # issue #573) drops it. `config.connect_args`, not `config.connect`,
        # for the same reason `_seednodes` above reads `seednode_args`
        # (btclib-org/btclib-node#1493). Built once, here, for the same "a
        # caller cannot change it mid-flight" reason as the two fields
        # above. `-addnode` has no equivalent field: `_added_peers`
        # below is grown and shrunk at runtime, which this one is not.
        self._connect_peers: tuple[str, ...] = tuple(
            dict.fromkeys(node.config.connect_args)
        )
        # Core's `m_added_node_params`, `AddNode`/`RemoveAddedNode`'s
        # own list (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the
        # v32.1 tag): every `-addnode` value `Config.addnode_args` keeps,
        # as given, plus whatever the `addnode` RPC's own `add`
        # (`add_added_peer`, reached from `rpc/callbacks.py`) has appended
        # and `remove` (`remove_added_peer`) not yet taken back out. `dict[str,
        # bool]`, not a `set`, for its insertion order: `GetAddedNodeInfo`
        # dials this list in the order `AddNode`'s own `push_back` built
        # it, oldest first. Read by `_open_added_peers` (the dial loop) and
        # by `_added_node` (`_should_pass_over_draw`'s own bound check),
        # each on this manager's own thread; written by
        # `add_added_peer`/`remove_added_peer`, reached from
        # `RpcManager`'s. The value is Core's
        # `AddedNodeParams::m_use_v2transport`: whether this peer is dialled
        # with BIP324. `_added_peers_lock` is what makes a read and a
        # write one step (btclib-org/btclib-node#1350). A `dict` collapses
        # an identical `-addnode` value repeated on the command line into
        # one entry, where Core's own vector keeps both -- a divergence
        # `AddedNodesContain`'s own bound (`_ADDED_NODES_BOUND` below)
        # inherits: a repeated value here takes one of its 24 slots
        # rather than one per repetition. Argued rather than fixed,
        # since the dedup is also what gives `add_added_peer` its own
        # O(1) "already added" check, string equality alone, the same
        # one Core's `AddNode` makes with a linear scan.
        # Core attempts v2 for every `-addnode` value if it supports v2
        # (`CConnman::Init`, `src/net.h`, same sha).
        self._added_peers: dict[str, bool] = dict.fromkeys(
            node.config.addnode_args, self.supports_v2transport()
        )
        self._added_peers_lock = threading.Lock()

        self.connections: dict[int, Connection] = {}
        # A connection accepted or dialled but not yet past `verack`,
        # kept out of `connections` so that nothing iterating it -- the
        # two sends of btclib-org/btclib-node#114, ping housekeeping,
        # `stop_all` -- can reach a peer the handshake has not cleared
        # to speak the rest of the protocol to:
        # btclib-org/btclib-node#131. `promote_connection` is the only
        # way out of this dict, and `callbacks.verack` is the only
        # caller, right where `P2pConnStatus.Connected` is set.
        self.pending_connections: dict[int, Connection] = {}
        # `promote_connection` pops from `pending_connections` and then
        # writes into `connections` -- two statements, not one -- and
        # `remove_connection` pops from `connections` and then, only if
        # that missed, from `pending_connections` -- two statements
        # again. `promote_connection` runs on `Node`'s own loop, off
        # `callbacks.verack`. `remove_connection` runs on both loops:
        # on this manager's off `Connection._close` and
        # `_prune_stale_connections`, for example, and on `Node`'s off
        # the `disconnectnode` RPC and `evict_tx_peer_if_full`. Unlocked,
        # a `remove_connection` whose first pop misses because the
        # connection is still pending can run its second pop after
        # `promote_connection` has already moved it, missing it there
        # too -- the connection is live in `connections` with nothing
        # having stopped it (btclib-org/btclib-node#358). This lock is
        # what makes the two pops and the pop-then-write one step
        # apiece; it is also what `_maybe_dial_more_peers` takes to
        # read both dicts as of one instant rather than two
        # (btclib-org/btclib-node#355). Held only across the dict
        # operations themselves in every case above -- never across an
        # `await`, and never across a call into `Connection` but one:
        # `_reconnection_for` asks the dropped connection's transport
        # `should_reconnect_v1`, which takes the transport's own two
        # locks, as Core's `DisconnectNodes` does under `m_nodes_mutex`.
        # The transport takes no lock of this manager, so the two cannot
        # deadlock. Nothing here blocks `Node`'s thread for longer than
        # a dict operation, or than the transport holds its own locks.
        #
        # `stop()`'s own closing sweep (below) takes this lock to read
        # and empty both dicts, as Core's `StopNodes` swaps `m_nodes`
        # out under `m_nodes_mutex`.
        self._connections_lock = threading.Lock()
        # `reserve_automatic_slot`'s reservations by `connection_type`:
        # a dial past its capacity check that has not yet registered or
        # given up. Guarded by `_connections_lock`; that method's
        # docstring says why the caps count them.
        self._reserved_outbound: Counter[str | None] = Counter()
        # Core's `m_reconnections` and its mutex: the v1 retries
        # `remove_connection` queues, from whichever thread drops the
        # connection, and `_perform_reconnections` drains on this
        # manager's loop. `_retrying` holds the entries being dialled,
        # no longer queued and still holding their slot. Never held
        # with `_connections_lock`.
        self._reconnections: deque[_Reconnection] = deque()
        self._retrying: list[_Reconnection] = []
        self._reconnections_lock = threading.Lock()
        # (command, payload, connection id, weight, receive time) -- the
        # weight, Core's `CNetMessage::GetMemoryUsage`, is what
        # `handle_p2p`/`handle_p2p_handshake` (`p2p/main.py`) weigh back
        # off `queued_recv_bytes`, `Connection.recv_flood_size`'s own
        # comment (`p2p/connection.py`) arguing why.
        # `handshake_messages` is drained whole every pass of `Node`'s
        # own loop rather than sharing `messages`'s own log2-scaled
        # share (btclib-org/btclib-node#462), and paces its own reads
        # against the same bound `messages` does: what that bound
        # answers is how large one pass's own backlog can grow before
        # draining it, not how long a backlog persists.
        # btclib-org/btclib-node#482
        #
        # Appended only from this manager's own event-loop thread --
        # every `Connection.run` coroutine, whichever connection it
        # belongs to, is multiplexed onto this one thread's asyncio loop
        # -- and popped only from `Node`'s, through
        # `Node._drain_message_queues`. Unlocked on both ends:
        # `deque.append` and `.popleft` are each wrapped
        # in their own `Py_BEGIN_CRITICAL_SECTION`/
        # `Py_END_CRITICAL_SECTION` (`Modules/_collectionsmodule.c` and
        # its clinic-generated wrapper, at python/cpython@f54fd2ab6e),
        # which locks the deque's own per-object mutex under a
        # free-threaded build and compiles to nothing under the ordinary
        # GIL one (`Include/critical_section.h`: "no-ops in
        # non-free-threaded builds") -- so a call from each thread can
        # never interleave its own mutation of the same deque with the
        # other's. What that does not cover, two threads calling the
        # same method on one deque at once, never happens here: this is
        # the only appender and `Node`'s thread the only popper.
        # btclib-org/btclib-node#484
        #
        # The receive time is the wall clock time the message was read
        # off the socket: Core's `CNetMessage::m_time`, which
        # `ProcessMessage` takes as `time_received` and reads only in its
        # `pong` handling (`src/net_processing.cpp`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag), as only
        # `callbacks.pong` reads it here. `handshake_messages` carries
        # the same, for what a connection sends before its `verack` is
        # processed (`Connection.parse_messages`).
        self.messages: deque[tuple[str, bytes, int, int, float]] = deque()
        self.handshake_messages: deque[tuple[str, bytes, int, int, float]] = deque()
        # Every nonce `add_pending_outbound_nonce` (below) has recorded
        # for an outbound connection still short of its own `verack` --
        # `promote_connection` and `remove_connection` below each
        # discard their own connection's entry, so this shrinks exactly
        # as those connections complete or close, rather than sitting
        # in a fixed-size ring. `is_self_connect_nonce` (below) is the
        # only reader, and both it and every write here go through
        # `_connections_lock` above, the same as `pending_connections`
        # and `connections` -- so a `remove_connection` discarding one
        # connection's entry on this manager's own thread can never
        # race a lookup for a different one on `Node`'s.
        self.pending_outbound_nonces: set[int] = set()
        # Core's `m_addr_fetches`: a seed name `query_dns_seed` (below,
        # called from `_dns_address_seed`, `run` scheduling that) could
        # not resolve at its `x9.` subdomain,
        # paired with the chain's port, `AddAddrFetch`'s own strDest.
        # `_process_addr_fetch` pops and dials this queue the way
        # `ProcessAddrFetch` does `m_addr_fetches`
        # (btclib-org/btclib-node#1284).
        self._addr_fetches: deque[tuple[str, int]] = deque()
        self.last_connection_id = -1
        # The key `keyed_net_group` hashes each peer's netgroup under,
        # Core's `nSeed0`/`nSeed1` for `RANDOMIZER_ID_NETGROUP`: drawn
        # once per process, so no peer can predict which netgroups the
        # eviction's first protection keeps.
        self._net_group_key = secrets.token_bytes(16)
        # The key `relay_destinations` hashes under, Core's `nSeed0` and
        # `nSeed1`: drawn once per process, so no peer can predict who an
        # address it sends is relayed to.
        self._addr_relay_key = (secrets.randbits(64), secrets.randbits(64))
        # The hosts `discourage` has recorded, by `host_key`: Core's
        # `BanMan::m_discouraged`, a `CRollingBloomFilter{50000,
        # 0.000001}` (`src/banman.h`, at bitcoin/bitcoin@f0de87f040, the
        # v32.1 tag). Like Core's, it treats a host never discouraged as
        # discouraged up to once in a million queries, and nothing resets
        # it. Not written to disk, so a restart forgets them. Locked, as
        # Core's `m_banned_mutex` guards its filter: `discourage` and
        # `is_discouraged` run on `Node`'s thread and on this manager's.
        self._discouraged = RollingBloomFilter(50_000, 0.000_001)
        self._discouraged_lock = threading.Lock()
        # Overwritten by `_arm_dial_loop` before any loop ever reads it
        # (`manage_connections` calls it first thing); the value here is
        # dead until then.
        self._last_dial_pass = 0.0

        # Set once the listening socket is bound and can hold a peer's
        # connection in its backlog. `is_alive()` says only that this
        # thread was started, which is true before `run` below has
        # scheduled anything, so a peer that dials on the strength of it
        # is refused -- and `dial` answers a refusal with None, which
        # `async_connect` drops. Nothing retries.
        self.listening = threading.Event()
        # set beside `listening`, in `_bind`, and never cleared: `stop`
        # clears `listening` once this thread has already ended, which on
        # its own reads exactly like a bind that never came up at all --
        # what `wait_until_listening` reads to tell the two apart
        # (btclib-org/btclib-node#1361)
        self.ever_listened = threading.Event()
        # Core's `mapLocalHost` as `IsLocal` reads it: this node's own
        # addresses, by `host_key`, the map being keyed by `CNetAddr`,
        # so `IsLocal` compares no port (`src/net.h`, `src/net.cpp`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag). `_add_local`
        # fills it. Written before `manage_connections` is scheduled and
        # read only by it, on this thread.
        self.local_addresses: frozenset[bytes] = frozenset()
        # `mapLocalHost` with its values, by the same key: the port and
        # score `_maybe_send_local_addr` chooses what to announce by.
        # `_local_lock` is `g_maplocalhost_mutex`: `_add_local` runs on this
        # thread, `seen_local` and `getnetworkinfo` on `Node`'s, so every
        # reach of `local_info` takes it, a reader through `local_snapshot`.
        self.local_info: dict[bytes, LocalService] = {}
        self._local_lock = threading.Lock()
        # set by `run` once it has bound, given up on binding, or been
        # told not to bind by `-listen=0`, which is what
        # `start_listener` waits on
        self._start_attempted = threading.Event()
        # Why the IPv4 bind failed, set by `run` before `_start_attempted`:
        # what Core's `CConnman::Bind` shows the user ahead of "Failed to
        # listen on any port", and `Node.run` hands on the same way
        self.bind_error: str | None = None

        self.loop = asyncio.new_event_loop()
        self.loop.getaddrinfo = partial(  # type: ignore[method-assign]
            _getaddrinfo, self.loop
        )
        # What `run` binds and `stop` closes -- kept here rather than
        # only inside the `with server_socket:` each of `server`'s own
        # tasks holds, since that alone depends on this manager's own
        # loop actually delivering that task's cancellation before
        # `stop` returns, which stop()'s own comment on the connections
        # sweep below is not the only place that can go wrong under
        # load (btclib-org/btclib-node#312). Read only by `run` and
        # `stop`, both on this manager's own object and never
        # concurrently -- `run` sets it once, from this thread, before
        # `stop` could possibly be reached by another.
        self._server_sockets: list[socket.socket] = []
        # Core's `m_onion_binds`: the address and port of each `=onion`
        # listener, which `server` finds a socket's own among. Filled by
        # `_bind` and read by `server`, both on this manager's thread.
        self._onion_binds: set[tuple[Host, int]] = set()
        # Core's `ListenSocket::m_permissions`: what each `-whitebind`
        # listener grants, which `server` reads for its own socket. Filled
        # by `_bind`, on this manager's thread, as `_onion_binds` is.
        self._listener_permissions: dict[socket.socket, NetPermissionFlags] = {}
        # `server`'s own accept queue, one per listening socket, kept
        # here rather than only local to `server`'s own frame so the two
        # `manager_test.py` tests naming btclib-org/btclib-node#386 can
        # land a connection into the live queue directly. What fills it
        # is `_accept_loop` below, a task rather than a reader callback
        # (btclib-org/btclib-node#430), and `server` consumes it the
        # same whichever fills it. Nothing in this class reads it
        # outside `server` and `_accept_loop`.
        self._accept_queues: dict[
            socket.socket,
            asyncio.Queue[
                tuple[socket.socket, tuple[str, int] | tuple[str, int, int, int]]
            ],
        ] = {}

    def _init_outbound_timers(self) -> None:
        """Set the state `_next_outbound` reads, each timer not yet drawn.

        Split out of `__init__` for ruff's statement ceiling.
        """
        # Core's `m_start_extra_block_relay_peers`, which
        # `DownloadManager` sets from `Node`'s thread once the tip is
        # close to the clock, and `_next_extra_block_relay`, the timer
        # `run` draws before the first pass.
        self.start_extra_block_relay_peers = False
        self._next_extra_block_relay = math.inf
        # Core's `next_feeler`, drawn by `run` as the other timer is
        self._next_feeler = math.inf
        # Core's `m_try_another_outbound_peer`, which `DownloadManager`
        # sets from `Node`'s thread on a stale tip and clears, and
        # `next_extra_network_peer`, drawn by `run`, with the network
        # `_next_outbound` last picked for it, Core's `preferred_net`.
        self.try_new_outbound_peer = False
        self._next_extra_network_peer = math.inf
        self._preferred_network = Network.IPV4

    def supports_v2transport(self) -> bool:
        """Return whether `NODE_P2P_V2` is among the services this node offers.

        Core's `GetLocalServices() & NODE_P2P_V2`, which every site that
        picks a transport asks (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040,
        the v32.1 tag).
        """
        return bool(local_services(self.node.config) & ServiceFlags.NODE_P2P_V2)

    def _use_v2transport_for(self, address: NetworkAddressV2) -> bool:
        """Return whether to dial `address` with BIP324: both sides offer it.

        Core's `addrConnect.nServices & GetLocalServices() & NODE_P2P_V2`,
        for a dial of an address rather than of a name. Without
        `-v1transport` every dial is v2, whatever the address says: the
        draw has already left out what only speaks v1 (`_v1_only`), and
        a seed's recorded services never name `NODE_P2P_V2`.
        """
        return self.supports_v2transport() and (
            not self.node.config.v1transport
            or bool(address.services & ServiceFlags.NODE_P2P_V2)
        )

    def _v1_only(self, address: NetworkAddressV2) -> bool:
        """Return whether, without `-v1transport`, `address` is left undialled.

        An address that does not advertise `NODE_P2P_V2` speaks v1 only,
        except one with exactly `SEEDS_SERVICE_FLAGS`, how a seed and a
        fixed seed are recorded: a fresh node has nothing else to dial,
        so it is dialled with v2. An address gossiped or added with exactly
        those flags is exempt too, and a v1-only one among them is dialled
        with v2 and dropped: the price of a fresh node finding any peer.
        Core has no such filter; it is this node's, for refusing v1
        (btclib-org/btclib-node#1190), argued in SECURITY.md's *Where
        this node departs from Bitcoin Core*.
        """
        return not (
            self.node.config.v1transport
            or address.services & ServiceFlags.NODE_P2P_V2
            or address.services == SEEDS_SERVICE_FLAGS
        )

    # One keyword per fact a connection starts with and keeps, none of
    # them a knob of another, and every caller passes them by name.
    def create_connection(  # noqa: PLR0913
        self,
        client: socket.socket,
        address: NetworkAddressV2,
        *,
        inbound: bool,
        automatic: bool = False,
        block_relay: bool = False,
        feeler: bool = False,
        prefer_evict: bool = False,
        addr_fetch: bool = False,
        addr_name: str | None = None,
        scope_id: int = 0,
        local_address: tuple[str, int] | None = None,
        inbound_onion: bool = False,
        granted: NetPermissionFlags | None = None,
        use_v2transport: bool = False,
    ) -> None:
        """Build a `Connection` for `client`, hold it pending, and start it.

        `use_v2transport` is Core's own `NodeOptions` field: the caller
        decides it, as `supports_v2transport` below and each dial site
        say. A failed v2 attempt is retried with v1 by `remove_connection`
        where `-v1transport` allows.

        Logs the id this connection is given beside the address it was
        accepted from or dialled to -- the one point every path into a
        connection shares, before any wire message is parsed, and so
        the only point at which a handshake exception raised before
        `callbacks.verack` reaches its own pairing (`p2p/callbacks.py`)
        still leaves this id resolvable to a peer. `verack`'s own line
        is not redundant with this one despite both naming an address:
        that one marks the handshake completing, this one marks the
        connection existing, and an operator reading `debug.log` wants
        both moments where a connection dies between them.
        btclib-org/btclib-node#611

        `network_address` never raises building that address here: an
        inbound `address` only ever comes from `peer_address` (`server`
        below), which only ever returns the two IP networks
        `network_address` accepts, and an outbound one only reaches
        this method once `dial` (`p2p/address.py`) has already returned
        a live socket for it, which `dial` itself never does for
        anything else (`UnsupportedAddressTypeError`) -- `address_sampler`
        (`p2p/address.py`) filtering `_maybe_dial_more_peers`'s own draw
        to the same two networks first is belt on top of that braces,
        not what does the guarding.

        `info`, matching `verack`'s own line: this runs once per
        connection actually made, dialled or accepted, never once per
        attempt -- `async_connect` and `_maybe_dial_more_peers` below
        only call this once `dial` has already returned a socket, so a
        dial that goes nowhere never reaches here to begin with.

        Unconditional on the address, like `verack`'s own line and for
        the same reason -- argued there rather than twice here: Core's
        analogous site, `CNode`'s own constructor (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag), gates the address on
        `fLogIPs`.

        `local_address` is the accepted socket's own address, concrete
        where the listener is bound to every interface, `None` for a
        dialled connection -- the only inbound path, `server` below, is
        the only caller that ever passes one.
        `conn.addr_cache_key`'s own docstring (`connection.py`) is
        where the key built from it is argued.

        `inbound_onion` is Core's own: the connection reached an `=onion`
        listener. Its peer's address is then the Tor daemon's, so no
        `-whitelist` entry is matched against it.

        `granted` is what the listener the connection reached grants
        (`-whitebind`), which `-whitelist` adds to.

        `scope_id` is the IPv6 scope of the peer's address: the one an inbound
        peer was accepted from, which `server` below passes, or the one
        `async_connect_host` dialled.
        """
        client.settimeout(0.0)
        self.last_connection_id += 1
        endpoint = network_address(address)
        self.logger.info(
            "%s %s, connection %s",
            "Accepted" if inbound else "Dialled",
            ip_and_port(str(endpoint.ip), endpoint.port),
            self.last_connection_id,
        )
        conn = Connection(
            self,
            client,
            address,
            self.last_connection_id,
            inbound=inbound,
            use_v2transport=use_v2transport,
            allow_v1=self.node.config.v1transport,
            send_buffer_max_size=self.node.config.send_buffer_max_size,
            recv_flood_size=self.node.config.receive_flood_size,
        )
        conn.automatic = automatic
        conn.inbound_onion = inbound_onion
        conn.permissions = self.whitelist.flags(
            None if inbound_onion else address,
            inbound=inbound,
            manual=not (automatic or addr_fetch),
            granted=granted,
        )
        conn.block_relay = block_relay
        conn.feeler = feeler
        conn.prefer_evict = prefer_evict
        conn.addr_fetch = addr_fetch
        conn.addr_name = addr_name
        conn.scope_id = scope_id
        conn.addr_bind = self._bind_address(client)
        conn.keyed_net_group = keyed_net_group(self._net_group_key, address)
        if local_address is not None:
            network_id = BIP155Network.TORV3 if inbound_onion else address.network_id
            conn.addr_cache_key = (network_id, *local_address)
        self.pending_connections[self.last_connection_id] = conn
        task = asyncio.run_coroutine_threadsafe(conn.run(), self.loop)
        conn.task = task

    def _bind_address(self, client: socket.socket) -> str | None:
        """Return `addrbind` for `client`: its own address, or `None`.

        Core's `GetBindAddress` (`src/netbase.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag), which `ConnectNode` and
        `AcceptConnection` call when they build a node. `None` is an
        `addrBind` that is not `IsValid`, for which `getpeerinfo` leaves
        `addrbind` out (`src/rpc/net.cpp`, same sha): where `getsockname`
        fails, which Core logs; where the family is neither IPv4 nor IPv6
        (`CService::SetSockAddr`, `src/netaddress.cpp`, same sha); and where
        `is_valid_host`, Core's `IsValid`, refuses the address. An IPv6
        address keeps its scope, which `CService::SetSockAddr` reads from
        `sin6_scope_id` (btclib-org/btclib-node#2266).
        """
        try:
            sockname = client.getsockname()
        except OSError:
            self.logger.warning("getsockname failed")
            return None
        if client.family not in {socket.AF_INET, socket.AF_INET6}:
            return None
        if not is_valid_host(ip_address(sockname[0])):
            return None
        return ip_and_port(sockname[0], sockname[1], sockaddr_scope(sockname))

    def promote_connection(self, connection_id: int) -> None:
        """Move a connection out of the handshake and into the herd.

        The only caller is `callbacks.verack`, right after it sets
        `P2pConnStatus.Connected` -- the two are one step, kept as two
        calls only because the status belongs to the connection and the
        dict it lives in belongs to the manager. `_connections_lock`
        (`__init__`) is what makes the pop and the write one step too,
        against `remove_connection`'s own two pops below, which this
        manager's own thread also runs.

        Successfully connected is exactly the state
        `pending_outbound_nonces` (`__init__`) has to stop answering
        for, so this connection's own nonce leaves it here too, inside
        the same locked block -- `discard` rather than a guarded pop,
        since an inbound connection's nonce, never added there, is just
        as harmless to ask it to remove; the `is not None` guard is only
        for `discard`'s own typing, `set[int]` rather than
        `set[int | None]`.
        """
        with self._connections_lock:
            conn = self.pending_connections.pop(connection_id, None)
            if conn is not None:
                self.connections[connection_id] = conn
                if conn.nonce is not None:
                    self.pending_outbound_nonces.discard(conn.nonce)

    def remove_connection(self, connection_id: int) -> None:
        """Drop `connection_id` from either table and stop it, if it was held.

        `_connections_lock` (`__init__`) is what makes the two pops one
        step, against `promote_connection`'s own pop-then-write. The
        same connection leaving `pending_connections` this way is one
        `pending_outbound_nonces` (`__init__`) has to stop answering for
        too, so its own nonce is discarded inside the same locked block,
        the same reason `promote_connection` above does it there rather
        than after. `conn.stop()` stays outside the lock, as every other
        call into `Connection` from in here does, bar the one
        `_reconnection_for` makes, which `__init__` argues.

        Queues the retry with v1 of an outbound connection whose
        transport asks for one (`_reconnection_for`), and logs it as Core
        does.
        """
        with self._connections_lock:
            conn = self.connections.pop(connection_id, None)
            handshaken = conn is not None
            if conn is None:
                conn = self.pending_connections.pop(connection_id, None)
            if conn is not None and conn.nonce is not None:
                self.pending_outbound_nonces.discard(conn.nonce)
            reconnection = self._reconnection_for(conn) if conn is not None else None
        if conn is not None:
            conn.stop()
            if handshaken:
                self._finalize(conn)
            if reconnection is not None:
                self.logger.log_debug(
                    "net", "retrying with v1 transport protocol for peer=%s", conn.id
                )
                with self._reconnections_lock:
                    self._reconnections.append(reconnection)

    def _reconnection_for(self, conn: Connection) -> _Reconnection | None:
        """Return the v1 retry of `conn`, or `None`; `_connections_lock` held.

        Core's `DisconnectNodes` (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag) queues one for every
        connection it drops, of any type, while the network is active
        and `ShouldReconnectV1` holds. It moves the node's grant to the
        entry. Here the slot an automatic or addr-fetch connection held
        is reserved again, in the same critical section that dropped the
        connection, so no cap check finds it free before the retry
        concludes; `_perform_reconnections` releases it. Without
        `-v1transport` there is no retry: Core has no such option, and
        this one is this node's, for refusing v1 (btclib-org/btclib-node#1190).
        """
        if not self.network_active or not conn.transport.should_reconnect_v1():
            return None
        if not self.node.config.v1transport:
            # the attempt was made and counted; only the retry is refused
            self.logger.log_debug(
                "net",
                "not retrying with v1 transport protocol for peer=%d (see -v1transport)",
                conn.id,
            )
            return None
        holds_slot = conn.automatic or conn.addr_fetch
        connection_type = None
        if not (conn.feeler or conn.addr_fetch):
            connection_type = (
                "block-relay-only" if conn.block_relay else "outbound-full-relay"
            )
        if holds_slot:
            self._reserved_outbound[connection_type] += 1
        return _Reconnection(
            conn.address,
            conn.addr_name,
            conn.automatic,
            conn.block_relay,
            conn.feeler,
            conn.addr_fetch,
            holds_slot,
            connection_type,
        )

    async def _perform_reconnections(self) -> None:
        """Retry each queued connection with v1, as `PerformReconnections` does.

        Called by `_open_addr_fetches`, this tree's `ThreadOpenConnections`
        arm, and by `_open_added_peers`, its `ThreadOpenAddedConnections`,
        and never by `manage_connections`: a retry by name resolves
        the name and dials each answer, which can take seconds, and a
        step of the housekeeping loop that awaited it would hold up every
        pass' `_prune_stale_connections` (btclib-org/btclib-node#1366).
        Core drains `m_reconnections` on its connection threads, never on
        the one that disconnects (`src/net.cpp`, same sha). An entry
        leaves the queue before its dial, and its slot is released once
        the dial has concluded: `create_connection` has registered the new
        connection by then.
        """
        while True:
            with self._reconnections_lock:
                if not self._reconnections:
                    return
                item = self._reconnections.popleft()
                self._retrying.append(item)
            try:
                await self._reconnect_v1(item)
            except Exception:
                self.logger.exception("Exception occurred")
            finally:
                with self._reconnections_lock:
                    self._retrying.remove(item)
                if item.holds_slot:
                    self.release_automatic_slot(item.connection_type)

    def _held_for_added(self) -> tuple[set[str], set[str]]:
        """Return the held addresses and names, those of retries too.

        A retry queued or being dialled counts as held for `-addnode`'s
        own check: Core moves the `semAddnode` grant into the entry, so
        the added peer keeps its slot. Not in `_held_addr_names` itself,
        which the retry's own `async_connect_host` asks.
        """
        by_address = self._held_resolved_addresses()
        by_name = self._held_addr_names()
        with self._reconnections_lock:
            retries = (*self._reconnections, *self._retrying)
        for item in retries:
            if item.addr_name is not None:
                by_name.add(item.addr_name)
            if can_connect(item.address):
                endpoint = network_address(item.address)
                by_address.add(ip_and_port(str(endpoint.ip), item.address.port))
        return by_address, by_name

    async def _reconnect_v1(self, item: _Reconnection) -> None:
        """Dial `item`'s peer again with v1, with the flags of the first dial.

        `OpenNetworkConnection`'s own refusals apply: an inactive
        network, and an address already held, discouraged or banned.
        A name is resolved again, as `ConnectNode` does for `m_dest`.
        The retry counts no failed dial: `attempt` only stamps the time,
        as `PerformReconnections`' `fCountFailure=false` does (`src/net.cpp`,
        at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
        """
        if not self.network_active:
            return
        if item.addr_name is not None:
            await self.async_connect_host(
                item.addr_name,
                self.node.chain.port,
                addr_fetch=item.addr_fetch,
                automatic=item.automatic,
                block_relay=item.block_relay,
                feeler=item.feeler,
                use_v2transport=False,
            )
            return
        with self._connections_lock:
            held = {
                host_key(conn.address)
                for conn in (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
            }
        if (
            host_key(item.address) in held
            or self.is_discouraged(item.address)
            or self.ban_man.is_peer_banned(item.address)
        ):
            return
        sock = await dial(item.address)
        self.peer_db.attempt(item.address)
        if sock:
            self.create_connection(
                sock,
                item.address,
                inbound=False,
                automatic=item.automatic,
                block_relay=item.block_relay,
                feeler=item.feeler,
                addr_fetch=item.addr_fetch,
                use_v2transport=False,
            )

    def _finalize(self, conn: Connection) -> None:
        """Tell the address table a handshaken connection is gone.

        Core's `FinalizeNode` (`src/net_processing.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag) calls
        `AddrMan::Connected` for a peer that completed its handshake and
        is a full outbound one: "only change visible addrman state for
        full outbound peers", so neither an inbound peer, nor a
        block-relay-only one, nor a feeler, which never completes the
        handshake there.
        """
        if not (conn.inbound or conn.block_relay or conn.feeler):
            self.peer_db.connected(conn.address)

    def add_pending_outbound_nonce(self, nonce: int) -> None:
        """Record `nonce` as this outbound, still-unhandshaken connection's own.

        The only caller is `Connection.own_version`, for an outbound
        connection. `_connections_lock` (`__init__`) is what every
        access to `pending_outbound_nonces` goes through -- this write
        included -- so it can never land between `is_self_connect_nonce`
        below reading the set and returning.
        """
        with self._connections_lock:
            self.pending_outbound_nonces.add(nonce)

    def is_self_connect_nonce(self, nonce: int) -> bool:
        """Whether `nonce` is a live, unhandshaken outbound connection's own.

        The only caller is `callbacks.version`. Matches Core's own live,
        per-connection search -- `CConnman::CheckIncomingNonce`,
        `net.cpp:360-376` at bitcoin/bitcoin@f0de87f040, the v32.1
        tag -- which walks every node still short of
        `fSuccessfullyConnected` and not `IsInboundConn()`, rather than
        a fixed-size ring: `pending_outbound_nonces` (`__init__`)
        reproduces that search by never holding an inbound connection's
        own nonce to begin with (`add_pending_outbound_nonce` above),
        not by filtering one out of a wider set at lookup time.

        That same walk also excludes a private-broadcast connection's
        own nonce, one candidate among the ones it visits -- the reason
        given there is a peer taking such a connection down must not be
        able to infer this node dropped it and learn its clearnet
        address from the disconnect. This tree has no private-broadcast
        connection, so nothing here excludes on that account, and
        nothing here depends on that exclusion existing either.

        Separately, `net_processing.cpp:3886` only calls that walk at
        all for a `version` arriving on an inbound connection -- a
        second restriction, on when the search runs rather than on what
        it searches, and not the one the paragraph above is about. Not
        reproduced here: the set already holds only outbound-origin
        nonces, so an ordinary peer's own draw is never found in it
        regardless of which side received the `version`, and asking
        unconditionally costs nothing extra.
        """
        with self._connections_lock:
            return nonce in self.pending_outbound_nonces

    def discourage(self, address: NetworkAddressV2) -> None:
        """Record the host `address` is on as discouraged, Core's `Discourage`.

        `maybe_discourage_and_disconnect` is the caller, and decides
        which hosts get here. A discouraged host is not dialled by
        `_maybe_dial_more_peers`, is refused by `server` once the
        inbound slots are nearly full and accepted otherwise as the
        first to evict, is left out of a `getaddr` answer, and is not
        stored from an `addr` or `addrv2`.

        Keyed by `host_key`, without the port, as Core's
        `BanMan::Discourage` is (`src/banman.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag).
        """
        key = host_key(address)
        with self._discouraged_lock:
            self._discouraged.add(key)

    def is_discouraged(self, address: NetworkAddressV2) -> bool:
        """Whether `address`'s host is discouraged, Core's `IsDiscouraged`."""
        key = host_key(address)
        with self._discouraged_lock:
            return key in self._discouraged

    def maybe_discourage_and_disconnect(self, conn: Connection) -> bool:
        """Drop `conn` for misbehaving, and discourage its host as Core would.

        Core's `MaybeDiscourageAndDisconnect` (`src/net_processing.cpp`,
        at bitcoin/bitcoin@f0de87f040, the v32.1 tag), answering whether
        the host was discouraged. A manual peer, one `-connect`,
        `-addnode` or the `addnode` RPC dialled, is neither discouraged
        nor dropped, and neither is a peer holding `NO_BAN`. An addr-fetch
        peer is not a manual one. A local peer is dropped alone, since
        discouraging it would discourage every peer on the same local
        address.
        Otherwise the host is discouraged and every connection held with
        it is dropped, whatever its port and its kind, as Core's
        `DisconnectNode(CSubNet(addr))` does (`src/net.cpp`, same sha).
        """
        address = conn.address
        if NetPermissionFlags.NO_BAN in conn.permissions:
            return False
        if not conn.inbound and not conn.automatic and not conn.addr_fetch:
            return False
        if can_addrv1(address) and is_local(address):
            conn.stop()
            return False
        self.discourage(address)
        key = host_key(address)
        with self._connections_lock:
            held = (*self.connections.values(), *self.pending_connections.values())
        conn.stop()
        for other in held:
            if other is not conn and host_key(other.address) == key:
                other.stop()
        return True

    def disconnect_subnet(self, subnet: Subnet) -> bool:
        """Drop every peer `subnet` matches, Core's `DisconnectNode(CSubNet)`.

        Whatever the connection's kind, a manual one included, and
        answering whether any matched (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag).
        """
        with self._connections_lock:
            held = (*self.connections.values(), *self.pending_connections.values())
        matched = [conn for conn in held if subnet.matches_peer(conn.address)]
        for conn in matched:
            conn.stop()
        return bool(matched)

    def get_network_active(self) -> bool:
        """Core's own `CConnman::GetNetworkActive`: this manager's own flag."""
        return self.network_active

    def _disconnect_if_inactive(self) -> None:
        """Drop every held connection while `network_active` reads `false`.

        Core's own `DisconnectNodes`, called every pass of
        `ThreadSocketHandler` and dropping every node it holds --
        inbound, pending and outbound alike, a manual one included --
        for as long as `fNetworkActive` reads false, not only the pass
        it first does (`src/net.cpp:1955-1963`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag). `set_network_active`
        below calls this once, at once, on the flip itself, the same
        shortcut `disconnect_subnet` above already takes for a bulk
        drop; `manage_connections` calls it again every pass while
        still inactive, which is the repeat Core's own loop makes and
        this node's own dial being asynchronous is why it is needed
        here too: a dial already past its own `network_active` gate
        when the flip runs registers into `pending_connections` only
        once `dial` itself returns, which can be well after that
        one-shot call already found nothing to drop. `conn.stop()` is
        idempotent, so a connection this already dropped costs nothing
        on a later pass that finds it again.
        """
        if self.network_active:
            return
        with self._connections_lock:
            held = (
                *self.connections.values(),
                *self.pending_connections.values(),
            )
        for conn in held:
            conn.stop()

    def set_network_active(self, *, active: bool) -> None:
        """Flip `network_active`, dropping every held connection on a `false`.

        Core's own `CConnman::SetNetworkActive` (`src/net.cpp`, at
        bitcoin/bitcoin@aef8a04966, past bitcoin/bitcoin#34213): only where
        `active` actually changed, drop every connection this node holds at
        once, `_disconnect_if_inactive`'s own docstring arguing why
        that is not the only time it runs.

        On a `false`, the block-relay-only peers held, the first two
        opened, become `anchors` before they are dropped, so they are
        dialled again once the network is active and are what `stop`
        writes. Anchors not yet tried stay where no peer is held.

        Reached from the `setnetworkactive` RPC, on `Node`'s own thread
        -- the same thread `disconnect_node` already calls
        `remove_connection` from, `_connections_lock` (`__init__`) being
        what makes that safe.
        """
        if self.network_active == active:
            return
        if not active and (held := self._block_relay_addresses()):
            with self._anchors_lock:
                self.anchors = held
        self.network_active = active
        self._disconnect_if_inactive()

    def reserve_automatic_slot(
        self, connection_type: str | None = None
    ) -> list[Connection] | None:
        """Check the outbound caps and reserve one slot, in one step.

        Core's `CConnman::AddConnection` checks the per-type cap, takes a
        `semOutbound` grant and runs `OpenNetworkConnection`
        synchronously, so its next call already counts the node the last
        one added (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
        tag). Here the dial runs later, on this manager's loop, and
        registers only once it connects: a check of held connections
        alone would let two callers in a row pass a cap only one of them
        fits under.

        So each cap counts held connections plus reservations, and the
        reservation is taken under the same `_connections_lock`
        acquisition as the check. The two caps, in `AddConnection`'s
        order:

        - per type: `max_outbound_full_relay` for `outbound-full-relay`
          and `max_outbound_block_relay` for `block-relay-only`, none for
          any other `connection_type`, as Core sets none for
          `ADDR_FETCH` or `FEELER`;
        - the shared pool, `max_automatic_outbound`, which every
          reservation and every automatic or addr-fetch connection
          counts against, each taking a `semOutbound` grant in Core.

        `connection_type` is `addconnection`'s own. `None` reserves a
        slot of the pool alone: `_maybe_dial_more_peers`' reservation,
        taken before its kind is chosen, and `_process_addr_fetch`'s.

        The caller releases the slot with `release_automatic_slot`, of
        the same `connection_type`, once the dial concludes. A dial that
        connected is a held connection by then: `create_connection`
        registers it before the release runs, both on this manager's
        loop with no `await` between them, so no check finds the dial
        counted as neither.

        Returns the automatic connections the check counted, or `None`
        where a cap was met and nothing was reserved.
        `_maybe_dial_more_peers` splits its own counts off that list
        rather than reading the connections a second time
        (btclib-org/btclib-node#367 argues the same for two reads).
        """
        with self._connections_lock:
            automatic = self._automatic_outbound_locked()
            full_relay, block_relay = _outbound_type_counts(automatic)
            per_type = {
                "outbound-full-relay": (full_relay, self.max_outbound_full_relay),
                "block-relay-only": (block_relay, self.max_outbound_block_relay),
            }
            if connection_type in per_type:
                held, cap = per_type[connection_type]
                if held + self._reserved_outbound[connection_type] >= cap:
                    return None
            reserved = self._reserved_outbound.total()
            if len(automatic) + reserved >= self.max_automatic_outbound:
                return None
            self._reserved_outbound[connection_type] += 1
            return automatic

    def release_automatic_slot(self, connection_type: str | None = None) -> None:
        """Release a slot `reserve_automatic_slot` took as `connection_type`."""
        with self._connections_lock:
            self._reserved_outbound[connection_type] -= 1

    def connect_typed(  # noqa: PLR0913
        self,
        dest: str,
        default_port: int,
        *,
        automatic: bool = False,
        block_relay: bool = False,
        feeler: bool = False,
        addr_fetch: bool = False,
        reserved: str | None = None,
        use_v2transport: bool = False,
    ) -> None:
        """Schedule `async_connect_host` on this manager's own loop.

        `addconnection`'s dial: `connect_host`'s sibling, for a caller
        setting the flags `create_connection` reads off a drawn automatic
        dial. `reserved` is the `connection_type` the caller's
        `reserve_automatic_slot` slot was taken as, released once the dial
        concludes; `None` where the caller reserved nothing. The release
        is in the `finally` of a coroutine wrapping the dial, since this
        method returns as soon as the dial is scheduled.
        """

        async def _dial_and_release() -> None:
            try:
                await self.async_connect_host(
                    dest,
                    default_port,
                    addr_fetch=addr_fetch,
                    automatic=automatic,
                    block_relay=block_relay,
                    feeler=feeler,
                    use_v2transport=use_v2transport,
                )
            finally:
                if reserved is not None:
                    self.release_automatic_slot(reserved)

        asyncio.run_coroutine_threadsafe(_dial_and_release(), self.loop)

    async def async_connect(self, address: NetworkAddressV2) -> None:
        """Dial `address` and, if it comes up, register the connection.

        Logged rather than silent where `dial` (p2p/address.py) comes
        back with nothing: unlike `_maybe_dial_more_peers` below, whose
        next pass draws another address, `connect` is only ever called
        once per already-resolved address -- a caller reaching for one
        specific peer it already holds as a `NetworkAddressV2`, a test
        connecting two nodes among them -- so a dial lost here has
        nothing behind it to try again, and would vanish with nothing in
        `debug.log` naming it (issue #1020). A caller holding a host
        rather than a resolved address, `-connect`/`-addnode`'s own
        redial among them, wants `async_connect_host` instead
        (btclib-org/btclib-node#1264).

        Refuses silently where `network_active` is false, the same
        `OpenNetworkConnection`'s own `if (!fNetworkActive) { return
        false; }` does (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the
        v32.1 tag) -- no log line there either, only the refusal.
        """
        if not self.network_active:
            return
        client = await dial(address)
        # Core's `ConnectNode` calls `Attempt` for every connection it
        # tries, a `-connect` or `-addnode` one too (`src/net.cpp`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag)
        self.peer_db.attempt(address)
        if client:
            self.create_connection(
                client,
                address,
                inbound=False,
                use_v2transport=self._use_v2transport_for(address),
            )
        else:
            endpoint = network_address(address)
            self.logger.info(
                "Dial to %s did not come up",
                ip_and_port(str(endpoint.ip), endpoint.port),
            )

    def connect(self, address: NetworkAddressV2) -> None:
        """Schedule `async_connect(address)` onto this manager's own loop."""
        asyncio.run_coroutine_threadsafe(self.async_connect(address), self.loop)

    async def _resolve_peer_host(self, host: str, port: int) -> list[Any] | None:
        """Return `host`'s `getaddrinfo` answers, `None` where it has none.

        `LookupIntern` (`src/netbase.cpp`, at bitcoin/bitcoin@f0de87f040, the
        v32.1 tag) hands an empty host to `getaddrinfo(name, nullptr)`, which
        finds no address for it: `bitcoind`, at the release
        `integration-bitcoind.yml` pins, makes no connection on macOS for
        `:28995` (Linux was not measured). Python's own `getaddrinfo("",
        port)` answers loopback on macOS, so the empty host is refused here,
        on every platform (btclib-org/btclib-node#1608).
        """
        if not host:
            return None
        try:
            return await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except socket.gaierror:
            return None

    async def async_connect_host(  # noqa: PLR0913
        self,
        dest: str,
        default_port: int,
        *,
        addr_fetch: bool = False,
        automatic: bool = False,
        block_relay: bool = False,
        feeler: bool = False,
        use_v2transport: bool = False,
    ) -> None:
        """Resolve `dest` and dial what it names, `ConnectNode`'s `pszDest` arm.

        `use_v2transport` is the caller's, as Core's `OpenNetworkConnection`
        takes it: a name has no services to ask.

        `dest` is Core's own `pszDest`, kept whole rather than split
        ahead of the call: `ConnectNode` itself resolves `Lookup(pszDest,
        default_port, ...)` from the raw destination string, not from a
        pre-split host and port, which is what lets a spec naming its
        own port -- `-connect=1.2.3.4:9999` -- reach `m_addr_name` with
        that port still on it, and a portless one without
        (btclib-org/btclib-node#1493). `lookup_host_port` below is this
        tree's own `Lookup`, called here rather than by any caller: a
        spec whose port is no port is looked up whole, as a name, and
        resolves to nothing (btclib-org/btclib-node#1292).

        `OpenNetworkConnection`'s own `AlreadyConnectedToHost(pszDest)`
        (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag)
        runs on the unresolved string first, before any resolve:
        compared against `m_addr_name`, not an address, because no
        address exists yet to key on. `addr_name` (`p2p/connection.py`)
        is this tree's own record of that string, held only by a
        connection this method itself dialled -- every other dial route
        leaves it `None`. Past that check, `ConnectNode` resolves
        `pszDest` (`src/net.cpp:411-431`, same sha), an internal answer
        dropped and the rest capped at `_MAX_RESOLVED_ADDRESSES`, in
        that order, before any of it is shuffled
        (btclib-org/btclib-node#1466): every answer shuffled, then
        validated and checked against `AlreadyConnectedToAddressPort`
        in that same, unmodified order, the whole attempt abandoned on
        the first answer either check refuses -- never on a later one
        alone, however many earlier answers would have connected --
        and only once every answer has cleared both checks does a
        second pass dial each in turn, the first that connects kept
        (btclib-org/btclib-node#1284). `addrman.Attempt`, which
        `async_connect` above also calls, is called once per candidate
        this second pass dials, as `ConnectNode`'s own `for` loop does
        regardless of `pszDest` -- a no-op where `peer_db` holds no
        entry for it, `PeerDB.attempt`'s own docstring.

        The one caller with its own retry, `_process_addr_fetch`, is the
        only one passing `addr_fetch=True`; the others -- `-connect` and
        `-addnode`'s own redial, the `addnode` RPC, `Node.run`'s startup
        dial -- want a dial that came up with nothing logged the way
        `async_connect` logs it, since nothing else names the attempt
        (btclib-org/btclib-node#1264). `automatic`, `block_relay` and
        `feeler` are `connect_typed`'s own (`addconnection`'s RPC),
        unset by every other caller: `create_connection` reads all four
        flags straight off whichever this call was given, the same
        fields a drawn automatic dial (`_dial_one_draw`) sets directly.

        Refuses silently where `network_active` is false, `async_connect`
        above's own docstring giving the citation.

        Each line logged writes `dest` as `masked_address` does, `'...'`
        where it may be a key given by mistake. Core writes `pszDest` whole
        (`src/net.cpp:421` and `:427`, same sha; SECURITY.md, "Where this
        node departs from Bitcoin Core").
        """
        if not self.network_active:
            return
        if dest in self._held_addr_names():
            self.logger.info(
                "Not opening a connection to %s, already connected to it by name",
                masked_address(dest) or dest,
            )
            return
        host, port = lookup_host_port(dest, default_port)
        answers = await self._resolve_peer_host(host, port)
        if answers is None:
            return
        # `dict.fromkeys`, not a `set`: the resolver's own answer order
        # is what `std::shuffle` shuffles in `ConnectNode`, so
        # deduplicating through a hash set here would let a `str` hash
        # seed decide an order the shuffle below is supposed to be the
        # only source of.
        #
        # Each answer keeps its IPv6 scope, the fourth element of an
        # `AF_INET6` sockaddr, which `dial` connects at: `WrappedGetAddrInfo`
        # (`src/netbase.cpp`, same sha) keeps `sin6_scope_id` too
        # (btclib-org/btclib-node#2292).
        found = list(
            dict.fromkeys(
                (str(sockaddr[0]), sockaddr_scope(sockaddr)) for *_, sockaddr in answers
            )
        )
        # `LookupIntern`'s own collection loop (`src/netbase.cpp:144-168`,
        # same sha): an internal answer is dropped rather than counted,
        # so it never takes one of the `_MAX_RESOLVED_ADDRESSES` slots a
        # valid answer further down the resolver's own order could have
        # filled instead. `is_valid`'s broader refusal below still runs,
        # unchanged, on whatever clears this and the cap together -- an
        # answer it refuses still aborts the whole attempt
        # (btclib-org/btclib-node#1284), matching `ConnectNode`'s own
        # `IsValid()` call on an answer `IsInternal` has already passed.
        found = [
            answer for answer in found if not is_internal(_legacy_ipv6(answer[0]))
        ][:_MAX_RESOLVED_ADDRESSES]
        secrets.SystemRandom().shuffle(found)
        addresses = [peer_address(ip, port) for ip, _ in found]
        # read after the lookup, as `ConnectNode` asks
        # `AlreadyConnectedToAddressPort` of each answer once resolved,
        # rather than off a snapshot taken before it
        with self._connections_lock:
            held = {
                endpoint_key(conn.address)
                for conn in (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
            }
        # First pass, over every answer: `ConnectNode` validates and
        # checks each resolved candidate before dialling any of them,
        # aborting the whole attempt on the first one either check
        # refuses -- a later, dialable candidate is never reached once
        # an earlier one in this same shuffled order has failed either
        # check.
        for (ip, _), address in zip(found, addresses, strict=True):
            if not is_valid(_legacy_ipv6(ip)):
                self.logger.log_debug(
                    "net",
                    "Resolver returned invalid address %s for %s",
                    ip_and_port(ip, port),
                    masked_address(dest) or dest,
                )
                return
            if endpoint_key(address) in held:
                self.logger.info(
                    "Not opening a connection to %s, already connected to %s",
                    masked_address(dest) or dest,
                    ip_and_port(ip, port),
                )
                return
        # Second pass: every candidate cleared both checks, so this
        # dials each in the same shuffled order until one connects.
        for (_, scope), address in zip(found, addresses, strict=True):
            sock = await dial(address, scope)
            self.peer_db.attempt(address)
            if sock:
                self.create_connection(
                    sock,
                    address,
                    inbound=False,
                    automatic=automatic,
                    block_relay=block_relay,
                    feeler=feeler,
                    addr_fetch=addr_fetch,
                    addr_name=dest,
                    scope_id=scope,
                    use_v2transport=use_v2transport,
                )
                return
        if not addr_fetch:
            self.logger.info("Dial to %s did not come up", masked_address(dest) or dest)

    def connect_host(
        self, dest: str, default_port: int, *, use_v2transport: bool = False
    ) -> None:
        """Schedule `async_connect_host` on this manager's own loop."""
        asyncio.run_coroutine_threadsafe(
            self.async_connect_host(
                dest, default_port, use_v2transport=use_v2transport
            ),
            self.loop,
        )

    def _prune_stale_connections(self, now: float) -> None:
        for conn in self.connections.copy().values():
            if conn.status == P2pConnStatus.Closed:
                self.remove_connection(conn.id)
                continue
            # Checked first and unconditionally, idle or not: Core's own
            # `SendMessages` (`net_processing.cpp`,
            # at bitcoin/bitcoin@f0de87f040, the v32.1 tag) returns on this
            # same check before ever reaching `MaybeSendPing`, so a
            # chatty addr-fetch peer is still cut at this bound, from
            # `m_connected` rather than from its last message
            # (btclib-org/btclib-node#1284).
            if conn.addr_fetch and now - conn.connected_time > _ADDR_FETCH_TIMEOUT:
                self.logger.log_debug(
                    "net",
                    "addrfetch connection timeout, disconnecting peer=%s",
                    conn.id,
                )
                self.remove_connection(conn.id)
                continue
            if not self._keep_alive(conn, now):
                continue
            self._maybe_send_local_addr(conn, now)
            self._send_queued_addrs(conn, now)
        for conn in self.pending_connections.copy().values():
            # Dropped `_PEER_CONNECT_TIMEOUT` after connecting, quiet or
            # not, as Core's `InactivityCheck` drops a connection short
            # of `fSuccessfullyConnected` (btclib-org/btclib-node#1169).
            # No ping in between: `ping` is as much a message the
            # handshake has to clear before it is sent as `inv` or `tx`
            # is (#131).
            # A v2 outbound attempt a v1-only peer refuses ends as a
            # `Closed` pending connection, dropped by `Connection._close`
            # or here, whichever runs first: `remove_connection` is Core's
            # `DisconnectNodes`, where it reads `ShouldReconnectV1`.
            if conn.status == P2pConnStatus.Closed or self._inactivity_check(
                conn, now, connected=False
            ):
                self.remove_connection(conn.id)

    def is_reachable(self, address: NetworkAddressV2) -> bool:
        """Whether this node reaches `address`'s network, `g_reachable_nets`."""
        return address.network_id in _REACHABLE_NETWORKS

    def relay_address(
        self, originator: Connection, address: NetworkAddressV2, now: float
    ) -> None:
        """Queue `address`, gossiped by `originator`, for one or two peers.

        `RelayAddress` (`src/net_processing.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag): an address on a
        network this node does not reach is relayed only if
        `is_relayable`. Only a peer taking part in address relay is
        chosen, and one that can carry `address`: `IsAddrCompatible`.
        Called on `Node`'s thread; `push_address` takes the
        lock the send on this manager's thread shares.
        """
        reachable = self.is_reachable(address)
        if not reachable and not is_relayable(address):
            return
        peers = {
            conn.id: conn
            for conn in self.connections.copy().values()
            if conn.addr_relay_enabled
            and conn.id != originator.id
            and (conn.prefer_addressv2 or can_addrv1(address))
        }
        for peer_id in relay_destinations(
            self._addr_relay_key,
            address,
            peers,
            reachable=reachable,
            now=now,
        ):
            peers[peer_id].push_address(address)

    def _maybe_send_local_addr(self, conn: Connection, now: float) -> None:
        """Tell `conn` where this node is reached, as `MaybeSendAddr` does.

        `MaybeSendAddr` and `GetLocalAddrForPeer` (`src/net_processing.cpp`
        and `src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag):
        to a peer that takes part in address relay, while listening and
        out of initial block download, once its turn has come -- at once
        for a new connection, then after an exponential wait of 24 hours
        on average. The first is sent alone, so that the peer's rate
        limit cannot drop it; a later one is queued with the addresses
        relayed, for `_send_queued_addrs`. Nothing is announced where
        `address_for_peer` finds no address.

        Before a later announcement `conn.addr_known` is reset, as Core
        resets `m_addr_known`.
        """
        if (
            not conn.addr_relay_enabled
            or not self.listen
            or self.node.is_initial_block_download
            or now < conn.next_local_addr_send
        ):
            return
        later = conn.next_local_addr_send != 0
        if later:
            conn.addr_known.reset()
        conn.next_local_addr_send = now + _exponential_delay(_LOCAL_ADDR_INTERVAL)
        peer = ip_address(conn.address.address)
        seen_as = None
        version = conn.version_message
        if self.discover and version is not None and is_routable(conn.address):
            seen = version.addr_recv
            seen_ip = seen.ip.ipv4_mapped or seen.ip
            seen_address = peer_address(str(seen_ip), seen.port)
            if is_routable(seen_address):
                # an outbound peer cannot see the listening port
                seen_as = (seen_ip, seen.port if conn.inbound else None)
        chosen = address_for_peer(
            self.local_snapshot(),
            peer,
            routable=is_routable(conn.address),
            listen_port=self._listen_port(),
            seen_as=seen_as,
            inbound_onion=conn.inbound_onion,
        )
        if chosen is None:
            return
        host, port = chosen
        services = local_services(self.node.config)
        address = host_record(host, port, int(now), int(services))
        self.logger.log_debug(
            "net", "Advertising address %s to peer=%s", address, conn.id
        )
        if later:
            conn.push_address(address)
        elif conn.prefer_addressv2:
            conn.send(AddrV2([address]))
        elif can_addrv1(address):
            conn.send(Addr([addr_entry(address)]))

    def _send_queued_addrs(self, conn: Connection, now: float) -> None:
        """Send `conn` the queued addresses, as `MaybeSendAddr` does.

        `MaybeSendAddr` (`src/net_processing.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag): once the wait since
        the last send, 30 seconds on average, is over, whatever
        `conn.addr_known` does not hold is sent in one message and
        recorded in it.
        """
        if not conn.addr_relay_enabled or now <= conn.next_addr_send:
            return
        conn.next_addr_send = now + _exponential_delay(_ADDR_BROADCAST_INTERVAL)
        unknown = []
        for address in conn.take_addresses():
            key = service_key(address)
            if key not in conn.addr_known:
                conn.addr_known.add(key)
                unknown.append(address)
        if not unknown:
            return
        if conn.prefer_addressv2:
            conn.send(AddrV2(unknown))
        else:
            conn.send(Addr([addr_entry(address) for address in unknown]))

    def _keep_alive(self, conn: Connection, now: float) -> bool:
        """Ping `conn` or drop it as Core does; whether it was kept.

        `MaybeSendPing` and `CConnman::InactivityCheck`
        (`src/net_processing.cpp` and `src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag): once
        `_inactivity_checks_due`, a peer whose `last_receive` or
        `last_send` is `_TIMEOUT_INTERVAL` old, or whose `pong` is that
        overdue, is dropped; otherwise it is sent a `ping` once
        `_PING_INTERVAL` has passed since the last and none is
        outstanding. A peer at `BIP0031_VERSION` or below has none
        outstanding.

        Once `_inactivity_checks_due`, a peer whose `pause_send` has held
        for `_TIMEOUT_INTERVAL` is dropped too, as `InactivityCheck` drops
        one whose `fPauseSend` has (bitcoin/bitcoin#36667, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag). A peer that reads
        slowly keeps `last_send` fresh, and one at `BIP0031_VERSION` or
        below owes no `pong`, so without this check such a peer stays
        paused while what is queued for it grows.

        Once `_inactivity_checks_due`, a peer that has never sent this
        node an octet, or never been sent one, is dropped too, as
        `InactivityCheck` drops any such node, connected or not. A peer
        past its handshake has octets both ways.

        Each drop logs the `-debug=net` line Core logs for its case:
        `_inactivity_check`'s, or `MaybeSendPing`'s for the `pong`. Core
        runs the two checks on two threads, so where both hold either
        line can come first; here `InactivityCheck`'s does.
        """
        # One read, not `conn.ping_sent` re-read below: `callbacks.pong`,
        # on the other thread, clears it the moment a pong answers this
        # connection's own ping, and a second read landing right after
        # that clear turned `now - 0` into an overdue pong, dropping a
        # peer for having just answered.
        # btclib-org/btclib-node#357
        ping_sent = conn.ping_sent
        if self._inactivity_check(conn, now, connected=True):
            self.remove_connection(conn.id)
            return False
        if (
            ping_sent
            and _inactivity_checks_due(conn, now)
            and now - ping_sent > _TIMEOUT_INTERVAL
        ):
            self.logger.log_debug(
                "net",
                "ping timeout: %fs, disconnecting peer=%d",
                now - ping_sent,
                conn.id,
            )
            self.remove_connection(conn.id)
            return False
        if not ping_sent and now - conn.ping_start > _PING_INTERVAL:
            conn.send_ping()
        return True

    def _inactivity_check(
        self, conn: Connection, now: float, *, connected: bool
    ) -> bool:
        """Whether to drop `conn` for inactivity, logging why where it is.

        `CConnman::InactivityCheck` (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag): nothing until
        `_inactivity_checks_due`; then, in Core's order and each with
        Core's `-debug=net` line, a peer never heard from or never sent
        to, a send or a receive `_TIMEOUT_INTERVAL` old, a pause that
        long, and last a connection short of `fSuccessfullyConnected`,
        which `connected` false stands for. Core's `m_last_recv` and
        `m_last_send` are stamped where `nRecvBytes` and `nSendBytes`
        grow, so the octet counts in `stats` say "never".
        """
        if not _inactivity_checks_due(conn, now):
            return False
        # `pause_send` first: `Connection._set_pause_send` writes the time
        # before the flag.
        paused = conn.pause_send
        has_never = ""
        if not conn.stats.bytes_recv:
            has_never += ", never received from peer"
        if not conn.stats.bytes_sent:
            has_never += ", never sent to peer"
        if has_never:
            reason = (
                f"socket no message in first {_PEER_CONNECT_TIMEOUT} seconds{has_never}"
            )
        elif now - conn.last_send > _TIMEOUT_INTERVAL:
            reason = f"socket sending timeout: {int(now - conn.last_send)}s"
        elif now - conn.last_receive > _TIMEOUT_INTERVAL:
            reason = f"socket receive timeout: {int(now - conn.last_receive)}s"
        elif paused and now - conn.pause_send_since > _TIMEOUT_INTERVAL:
            reason = f"send buffer full for {int(now - conn.pause_send_since)}s"
        elif connected:
            return False
        elif (
            conn.transport.get_info().transport_type is TransportProtocolType.DETECTING
        ):
            reason = "V2 handshake timeout"
        else:
            reason = "version handshake timeout"
        self.logger.log_debug("net", "%s, disconnecting peer=%d", reason, conn.id)
        return True

    def _maybe_add_fixed_seeds(self) -> None:
        """Add the chain's fixed seeds for every reachable network held empty.

        `CConnman::ThreadOpenConnections`'s own step ahead of its draw
        (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag):
        once `_FIXED_SEEDS_DELAY` has passed, or at once where DNS
        seeding is off and neither `-addnode` nor `-seednode` was given,
        and once only.
        """
        now = clock.now()
        checked_at = time.monotonic()
        if not self.add_fixed_seeds or checked_at < self._next_fixed_seeds_check:
            return
        self._next_fixed_seeds_check = checked_at + _FIXED_SEEDS_CHECK_INTERVAL
        empty = [
            network
            for network in _REACHABLE_NETWORKS
            if not self.peer_db.holds_network(network)
        ]
        if not empty:
            return
        if now > self._dial_start + _FIXED_SEEDS_DELAY:
            self.logger.info(
                "Adding fixed seeds as 60 seconds have passed and addrman is "
                "empty for at least one reachable network"
            )
        elif (
            not self.use_dns_seed
            and not self.use_seednodes
            and not self._has_added_peers()
        ):
            self.logger.info(
                "Adding fixed seeds as -dnsseed=0 (or IPv4/IPv6 connections are "
                "disabled via -onlynet) and neither -addnode nor -seednode are "
                "provided"
            )
        else:
            return
        seeds = [
            address
            for address in fixed_seed_addresses(self.node.chain.fixed_seeds)
            if address.network_id in empty
        ]
        # time_penalty=0, not `add_addresses`'s own gossip default:
        # `ThreadOpenConnections` calls `addrman.get().Add(seed_addrs,
        # local)` with no third argument (`src/net.cpp`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag), and
        # `AddrManImpl::Add`'s own default for that argument is `0s`
        # (`src/addrman.h`, same sha) -- a fixed seed already carries
        # `fixed_seed_addresses`'s own one-to-two-week backdating
        # (btclib-org/btclib-node#1571); the flat 2h penalty is
        # `net_processing.cpp`'s own explicit argument on the gossip
        # path alone, not `Add`'s default.
        self.peer_db.add_addresses(
            seeds, source=internal_source("fixedseeds"), time_penalty=0
        )
        self.add_fixed_seeds = False
        self.logger.info("Added %s fixed seeds from reachable networks.", len(seeds))

    def _automatic_outbound_locked(self) -> list[Connection]:
        """`_automatic_outbound`'s own filter, `_connections_lock` already held.

        Split out so `reserve_automatic_slot` can read this count and
        reserve a slot in the one critical section, rather than taking
        the lock twice with another caller able to run in between.
        `not conn.inbound` matches this method's own docstring, never
        true together with `conn.automatic` or `conn.addr_fetch` in any
        real dial this tree makes -- `create_connection`'s every
        inbound caller (`server`, below) passes neither -- kept
        explicit anyway, the same defensive shape Core's own switch
        keeps by returning `false` on `ConnectionType::INBOUND` before
        ever reaching its shared grant, rather than by argument that an
        inbound connection could not name itself automatic.
        """
        return [
            conn
            for conn in (
                *self.connections.values(),
                *self.pending_connections.values(),
            )
            if not conn.inbound and (conn.automatic or conn.addr_fetch)
        ]

    def _automatic_outbound(self) -> list[Connection]:
        """Return the connections holding what Core's `semOutbound` grants.

        This node's own automatic dials, pending ones included, and not
        inbound or manual peers -- `conn.addr_fetch` alongside
        `conn.automatic` because `_process_addr_fetch`'s own dial
        (`addr_fetch=True`) never sets the latter, though
        `ProcessAddrFetch` takes the identical grant for it
        (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
        Locked for the reason `_maybe_dial_more_peers` gives.
        """
        with self._connections_lock:
            return self._automatic_outbound_locked()

    def _held_addr_names(self) -> set[str]:
        """Return the `addr_name` every held connection was dialled by.

        `async_connect_host`'s own `AlreadyConnectedToHost` gate keys on
        this rather than on an address: a connection dialled by name
        (`create_connection`'s own `addr_name`) is the only kind that
        carries one at all, `conn.addr_name` being `None` for every
        other dial route. `_is_held` below is the name arm of
        `-addnode`'s own held check, `mapConnectedByName`'s equivalent
        (btclib-org/btclib-node#1498).
        """
        with self._connections_lock:
            return {
                conn.addr_name
                for conn in (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
                if conn.addr_name is not None
            }

    def _held_resolved_addresses(self) -> set[str]:
        """Return every held connection's own peer address, `ip_and_port` text.

        Core's `mapConnected[pnode->addr]` (`GetAddedNodeInfo`,
        `src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag):
        built from every held connection's own resolved address,
        whatever route opened it -- inbound, an automatic outbound
        dial, or a manual one -- unlike `_held_addr_names` above, which
        only ever sees a connection this node itself dialled by name.
        `_is_held` below is the literal-IP arm of `-addnode`'s own held
        check, matched against this rather than against `addr_name`,
        since Core's own map there keys on the resolved `CService`
        regardless of how the connection was opened
        (btclib-org/btclib-node#1498). A non-IP network -- unreachable
        by `_REACHABLE_NETWORKS`, so never actually held here -- is
        skipped rather than raised on, the same guard `can_connect`
        gates a dial with.
        """
        with self._connections_lock:
            addresses = [
                conn.address
                for conn in (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
            ]
        return {
            ip_and_port(str(network_address(address).ip), address.port)
            for address in addresses
            if can_connect(address)
        }

    def _is_held(self, node_str: str, by_address: set[str], by_name: set[str]) -> bool:
        """Whether `node_str` is already held, Core's own literal/name split.

        `GetAddedNodeInfo` (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag) runs `LookupNumeric`
        on the spec first: where it answers a valid `CService` --
        `node_str` names an address, `_numeric_endpoint`'s own question
        -- the spec is matched against `mapConnected`, every held
        connection's own resolved address, whatever route opened it.
        Otherwise the spec is a name, matched against
        `mapConnectedByName`, `addr_name` alone. A literal-IP spec is
        never matched by `addr_name` alone: `addr_name` can differ from
        `_numeric_endpoint`'s own endpoint once a spec's own port
        survives onto it, and an `-addnode=1.2.3.4` would then not
        recognize a connection this node holds to `1.2.3.4` under a
        `-connect`- or `onetry`-given `addr_name` of its own
        (btclib-org/btclib-node#1493, btclib-org/btclib-node#1498).
        """
        endpoint = self._numeric_endpoint(node_str)
        if endpoint is not None:
            host, port = endpoint
            return (
                not isinstance(host, SpecialAddress)
                and ip_and_port(str(host), port) in by_address
            )
        return node_str in by_name

    def _full_outbound_count(self) -> int:
        """Return Core's `GetFullOutboundConnCount`: handshaken, full-relay.

        `fSuccessfullyConnected && IsFullOutboundConn()` (`src/net.cpp`,
        at bitcoin/bitcoin@f0de87f040, the v32.1 tag): a connection past
        its handshake -- promoted into `connections`, `pending_connections`
        left out unlike `_automatic_outbound` above -- that is automatic
        and neither block-relay-only, a feeler nor an addr-fetch. Locked
        for the same reason `_automatic_outbound` is. Not
        `_maybe_add_seednode`'s own `full_relay` below: that one is
        `ThreadOpenConnections`'s own `nOutboundFullRelay`, which counts
        `IsFullOutboundConn()` over every node in `m_nodes` including one
        still mid-handshake, a distinct count from `GetFullOutboundConnCount`'s
        `fSuccessfullyConnected`-gated one this method stands for
        (`src/net.cpp`, same sha, `ThreadOpenConnections`'s own loop
        versus `CConnman::GetFullOutboundConnCount`).
        """
        with self._connections_lock:
            return sum(
                bool(
                    conn.automatic
                    and not conn.block_relay
                    and not conn.feeler
                    and not conn.addr_fetch
                )
                for conn in self.connections.values()
            )

    def _arm_dial_loop(self) -> None:
        """Anchor `_dial_start` and the seednode drip-feed's own timer.

        Called once, where `manage_connections` begins the dial loop --
        not at construction, the same reasoning `_dial_start` was
        already re-anchored here for. A delay between building this
        manager and the loop actually starting (store loading, and
        anything else `Node.__init__` does first) must not let
        `_next_seednode_at` expire before the loop's own first pass ever
        runs: that would let a call to `_maybe_add_seednode` below queue
        a `-seednode` value immediately on that first pass even with
        `peer_db` already holding something, which is the "wait" branch
        the drip-feed exists to take (btclib-org/btclib-node#1192).
        """
        self._dial_start = clock.now()
        # Anchored at the same instant as `_dial_start`, not backdated:
        # Core's own first pass sleeps its full 500ms before its first
        # draw exactly as every later pass does --
        # `m_interrupt_net->sleep_for(500ms)` runs once per iteration of
        # `ThreadOpenConnections`'s `while` loop, ahead of "Choose an
        # address to connect to", with no earlier exit from that loop
        # skipping it (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the
        # v32.1 tag). So this (re)start's first pass waits
        # `_AUTOMATIC_DIAL_INTERVAL` too, the same as every pass after
        # it -- no shortcut for a loop armed a while after this manager
        # was built (btclib-org/btclib-node#1379).
        self._last_dial_pass = time.monotonic()
        # Core's own `add_addr_fetch`'s initial value: the first
        # `-seednode` is queued as soon as this pass starts where
        # `peer_db` holds nothing at all yet, rather than waiting for the
        # first `_ADD_SEEDNODE_INTERVAL`.
        self._seednode_addr_fetch_due = self.use_seednodes and self.peer_db.is_empty
        # Core's own `seed_node_timer = NodeClock::now()`, set at the same
        # point `start` is above, with the drip-feed's own first check
        # already `_ADD_SEEDNODE_INTERVAL` ahead of it: where the
        # immediate arm above did not already fire, the first drip-fed
        # value still waits the full interval rather than firing on this
        # loop's very first pass.
        self._next_seednode_at = self._dial_start + _ADD_SEEDNODE_INTERVAL

    def _maybe_add_seednode(self) -> None:
        """Queue one `-seednode` value onto `_addr_fetches`, drip-fed.

        Core's own `add_addr_fetch`/`seed_node_timer` in
        `ThreadOpenConnections` (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040,
        the v32.1 tag): the first value is queued as soon as this pass
        starts where `peer_db` holds no address at all yet
        (`_arm_dial_loop`'s own `_seednode_addr_fetch_due`), and one more
        every `_ADD_SEEDNODE_INTERVAL` seconds while fewer than
        `_SEED_OUTBOUND_CONNECTION_THRESHOLD` full-relay peers are held,
        until `_seednodes` runs out. `_process_addr_fetch` is what
        actually dials the queue, the same as a DNS seed's own unanswered
        name.
        """
        if not self._seednodes:
            return
        now = clock.now()
        if self._seednode_addr_fetch_due:
            self._seednode_addr_fetch_due = False
            self._next_seednode_at = now + _ADD_SEEDNODE_INTERVAL
            self._addr_fetches.append(self._seednodes.pop())
            return
        automatic = self._automatic_outbound()
        full_relay = (
            len(automatic)
            - sum(conn.block_relay for conn in automatic)
            - sum(conn.feeler for conn in automatic)
        )
        due = now >= self._next_seednode_at
        if full_relay >= _SEED_OUTBOUND_CONNECTION_THRESHOLD or not due:
            return
        self._next_seednode_at = now + _ADD_SEEDNODE_INTERVAL
        self._addr_fetches.append(self._seednodes.pop())

    def _maybe_dump_banlist(self, now: float) -> None:
        """Dump the ban list every `DUMP_BANS_INTERVAL` seconds of steady time.

        `now` is a `time.monotonic()` reading: Core's scheduler runs
        `DumpBanlist` on the steady clock, which `setmocktime` leaves alone.
        """
        if now - self._last_ban_dump < DUMP_BANS_INTERVAL:
            return
        self._last_ban_dump = now
        self.ban_man.dump()

    async def _maybe_dial_more_peers(self) -> None:
        # `-connect`'s own other half: `peer_db`'s table is never drawn
        # from at all, on top of `run` below never scheduling the DNS
        # lookup that would otherwise fill it. `_open_connect_peers`
        # dials `_connect_peers` on its own standing loop, which does
        # not pass through here.
        if not self.use_addrman_outgoing:
            return
        # The targets do not depend on how far this node has synced:
        # `ThreadOpenConnections` opens a full-relay connection whenever
        # `nOutboundFullRelay < m_max_outbound_full_relay`, from its first
        # pass on. Which peer headers are synced from, one at a time until
        # the best header is recent and one more per block announced by
        # `inv`, is `DownloadManager.sync_headers`'s and `callbacks.inv`'s
        # choice, as it is `net_processing`'s in Core, not a cap on how
        # many peers are dialled.
        #
        # Only this method's own dials count against the targets, pending
        # ones included: `CConnman::ThreadOpenConnections` counts
        # `IsFullOutboundConn()` and `IsBlockOnlyConn()` peers in
        # `m_nodes`, handshake finished or not, and leaves inbound and
        # `MANUAL` ones out (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040,
        # the v32.1 tag). Inbound connections cost an attacker nothing, so
        # counting them would let enough of them stop this node choosing
        # any peer of its own. A dial still in flight is in neither table
        # and in neither count: `ThreadOpenConnections` finishes its own
        # `OpenNetworkConnection` before it counts again, as
        # `manage_connections` awaits this method before its next pass.
        #
        # Locked, and the snapshot below locks separately rather than
        # sharing this one: `promote_connection` moves a connection
        # between `connections` and `pending_connections` in two
        # statements, so two unlocked reads, one of each dict, could
        # each miss it, out of
        # `connections` because the read ran before the write, out of
        # `pending_connections` because it ran after the pop, and this
        # count would then undercount a node that already has enough
        # peers (btclib-org/btclib-node#367). A second acquisition
        # rather than one covering both this count and the snapshot
        # below is what keeps the early returns cheap: most passes,
        # once the node already holds enough peers, return ahead of the
        # snapshot, and
        # building `already_connected` -- which such a pass would only
        # throw away -- is not owed every 100 ms just because this
        # count is.
        # Core's `semOutbound` grant, taken before the kind is chosen:
        # `reserve_automatic_slot` counts an `addconnection` dial still
        # in flight too, and its docstring says why. Released in the
        # `finally` below whatever this pass goes on to do.
        automatic = self.reserve_automatic_slot()
        if automatic is None:
            return
        try:
            full_relay, block_relay = _outbound_type_counts(automatic)
            # Past the grant and ahead of the two targets, as Core takes
            # a `semOutbound` grant and then adds fixed seeds and queues
            # a `-seednode` before it counts peers of either kind, so a
            # node holding all of them still seeds. Guarded as the draw
            # below is: `add_addresses` writes to the store.
            try:
                self._maybe_add_fixed_seeds()
                self._maybe_add_seednode()
            except Exception:
                self.logger.exception("Exception occurred")
            kind = self._next_outbound(full_relay, block_relay)
            # an anchor is tried whatever the table holds, as Core tries
            # it ahead of `addrman`
            if kind is None or (kind is not _Outbound.ANCHOR and self.peer_db.is_empty):
                return
            # By host, as Core's `AlreadyConnectedToAddress(const CNetAddr&)`
            # compares each node's address with no port (`src/net.cpp`,
            # at bitcoin/bitcoin@f0de87f040, the v32.1 tag): a host this
            # node holds any connection with, an inbound one on its
            # ephemeral port included, is not dialled again on another
            # port.
            #
            # Locked for the same reason the count above is
            # (btclib-org/btclib-node#355).
            with self._connections_lock:
                connected = (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
            already_connected = {host_key(conn.address) for conn in connected}
            # One outbound peer per network group, as
            # `CConnman::ThreadOpenConnections` keeps them: the groups of
            # its `MANUAL`, `OUTBOUND_FULL_RELAY` and `BLOCK_RELAY` peers,
            # which here are every connection neither inbound, a feeler,
            # nor an addr-fetch, pending ones included --
            # `IsOutboundOrBlockRelayConn` answers false for `ADDR_FETCH`
            # too (`src/net.h`, same sha). A peer off IPv4 and IPv6 adds
            # no group, as Core adds none for Tor, I2P or CJDNS
            # (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
            # tag).
            outbound = [
                conn.address
                for conn in connected
                if not conn.inbound and not conn.feeler and not conn.addr_fetch
            ]
            outbound_net_groups = {
                net_group(address) for address in outbound if can_addrv1(address)
            }
            # Core records a failed attempt only once the node holds
            # enough outbound peers to be online: the groups of its
            # IPv4 and IPv6 peers plus its Tor, I2P and CJDNS ones reach
            # `min(m_max_automatic_connections - 1, 2)`
            # (`CConnman::ThreadOpenConnections`, same sha). A node whose
            # peers are all in one group, a local network's, is not.
            count_failures = len(outbound_net_groups) + sum(
                not can_addrv1(address) for address in outbound
            ) >= min(self._max_automatic_connections - 1, 2)
            try:
                await self._dial_one_draw(
                    already_connected,
                    outbound_net_groups,
                    kind,
                    count_failures=count_failures,
                )
            except Exception:
                self.logger.exception("Exception occurred")
        finally:
            self.release_automatic_slot()

    async def _dial_one_draw(
        self,
        already_connected: set[bytes],
        outbound_net_groups: set[bytes],
        kind: _Outbound,
        *,
        count_failures: bool,
    ) -> None:
        """Take an anchor or draw from the table, and dial at most once.

        The dial is of `kind`, an anchor's being block-relay-only.
        Split out of `_maybe_dial_more_peers` for ruff's complexity
        ceiling; that method's own `try` guards it.
        """
        feeler = kind is _Outbound.FEELER
        # Core's `addrman.get().ResolveCollisions()`, ahead of the draw
        # and of an anchor alike (`CConnman::ThreadOpenConnections`)
        self.peer_db.resolve_collisions()
        address = None
        if kind is _Outbound.ANCHOR:
            address = self._pop_anchor(outbound_net_groups)
        if address is None:
            network = self._preferred_network if kind is _Outbound.NETWORK else None
            address = self._draw(
                outbound_net_groups,
                already_connected,
                feeler=feeler,
                network=network,
            )
        if address is None:
            return
        if feeler:
            # Core's "small amount of random noise before connection
            # to avoid synchronization", ahead of the checks
            # `OpenNetworkConnection` makes
            await asyncio.sleep(secrets.SystemRandom().uniform(0, _FEELER_SLEEP_WINDOW))
        # `OpenNetworkConnection`'s `fNetworkActive` gate, where Core
        # reaches it: past the grant, the fixed seeds, the `-seednode`
        # queue and the draw, so an inactive network still seeds
        # (`async_connect`'s docstring has the citation). While the
        # network is off `_next_outbound` chooses no anchor. A flip
        # between that check and `_pop_anchor` still loses the one
        # popped: Core's `ThreadOpenConnections` reads `fNetworkActive`
        # and pops `m_anchors` in two steps too (`src/net.cpp`,
        # at bitcoin/bitcoin@aef8a04966).
        if not self.network_active:
            return
        # `OpenNetworkConnection` (`src/net.cpp`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag) returns without
        # dialling a peer already connected, discouraged or banned, a
        # discouraged one being one this node dropped for cause
        # (btclib-org/btclib-node#283). `already_connected` is by host,
        # as `_maybe_dial_more_peers` above builds it.
        if (
            host_key(address) in already_connected
            or self.is_discouraged(address)
            or self.ban_man.is_peer_banned(address)
        ):
            return
        sock = await dial(address)
        # an anchor's dial too, `ConnectNode` calling `Attempt` for each,
        # with the `fCountFailure` `ThreadOpenConnections` passes
        self.peer_db.attempt(address, count_failure=count_failures)
        if sock:
            self.create_connection(
                sock,
                address,
                inbound=False,
                automatic=True,
                block_relay=kind in {_Outbound.BLOCK_RELAY, _Outbound.ANCHOR},
                feeler=feeler,
                use_v2transport=self._use_v2transport_for(address),
            )

    def _pop_anchor(self, outbound_net_groups: set[bytes]) -> NetworkAddressV2 | None:
        """Pop an anchor off the back of `anchors`, `None` once none is left.

        Passed over, as Core's loop `continue`s ahead of counting a try:
        one this node cannot dial, one `CNetAddr::IsValid` refuses, one
        this node's own by `local_addresses`, one short of the desirable
        services, one `_v1_only` refuses, and one in a network group an
        outbound peer already holds.
        """
        while True:
            with self._anchors_lock:
                if not self.anchors:
                    return None
                anchor = self.anchors.pop()
            if (
                can_connect(anchor)
                and is_valid(network_address(anchor).ip)
                and host_key(anchor) not in self.local_addresses
                and has_all_desirable_services(self.node, anchor.services)
                and not self._v1_only(anchor)
                and not (
                    can_addrv1(anchor) and net_group(anchor) in outbound_net_groups
                )
            ):
                endpoint = network_address(anchor)
                self.logger.log_debug(
                    "net",
                    "Trying to make an anchor connection to %s",
                    ip_and_port(str(endpoint.ip), endpoint.port),
                )
                return anchor

    def _draw(
        self,
        outbound_net_groups: set[bytes],
        already_connected: set[bytes],
        *,
        feeler: bool,
        network: Network | None,
    ) -> NetworkAddressV2 | None:
        """Draw from the table up to `_MAX_DRAWS_PER_PASS` times.

        An extra network peer draws on `network` alone, Core's
        `Select(false, {preferred_net})`.

        A feeler draws from the gossiped addresses not in the answered
        table, which `address_sampler` reads unfiltered by age
        (btclib-org/btclib-node#1434), standing in for Core's
        `Select(true, ...)` of the new table. It is held to no network
        group, and wants only `MayHaveUsefulAddressDB` of what it draws.
        Each draw of a feeler asks `select_tried_collision` first, as
        Core's loop asks `SelectTriedCollision`: the old entry it names is
        dialled, and its handshake is what `Good_` reads as an answer. One
        this node is already connected to is marked good instead, since
        that connection cannot be made, and the feeler draws from the
        new table.
        """
        # A draw in the group of an outbound peer, or a feeler's draw of
        # an address with no useful address table, is followed by
        # another, up to `_MAX_DRAWS_PER_PASS`, as Core's loop
        # `continue`s on either: one draw a pass would stall wherever
        # the table is mostly such peers (btclib-org/btclib-node#1201).
        draw = self.peer_db.address_sampler(new_only=feeler, network=network)
        now = clock.now()
        # Core's `nTries`, which counts the draw it is about to make
        for tries in range(1, _MAX_DRAWS_PER_PASS + 1):
            address = self.peer_db.select_tried_collision() if feeler else None
            if address is not None and host_key(address) in already_connected:
                self.peer_db.add_active_address(address)
                address = None
            if address is None:
                address = draw()
            # `is_empty` answers whether the table holds anything,
            # not whether it holds anything this node can dial, so
            # `_maybe_dial_more_peers`'s guard lets a table of ipv6
            # and onion addresses through. The draw is what knows,
            # and it answers with nothing: this pass has nothing to
            # do, and `manage_connections`'s sleep is what keeps that
            # from being a spin.
            if address is None:
                return None
            if (
                not feeler
                and can_addrv1(address)
                and net_group(address) in outbound_net_groups
            ):
                continue
            # "if we selected an invalid or local address, restart": an
            # address `_discover` found to be this node's own ends the
            # pass, on any port, as `IsLocal` compares the host alone
            if host_key(address) in self.local_addresses:
                return None
            if self._passed_over(address, tries, now, feeler=feeler):
                continue
            # any other draw ends the pass, as Core's loop breaks with it
            return address
        return None

    # One return per arm of `ThreadOpenConnections`' own if/else chain.
    def _next_outbound(  # noqa: PLR0911
        self, full_relay: int, block_relay: int
    ) -> _Outbound | None:
        """Which automatic connection to open next, `None` for none.

        The order is `ThreadOpenConnections`'s own (`src/net.cpp`, at
        bitcoin/bitcoin@aef8a04966, past bitcoin/bitcoin#34213): an anchor while
        the network is active, one is left and the block-relay-only target is
        unmet, then full-relay up to its target, then block-relay-only up
        to its own, then one full-relay peer past the target while
        `try_new_outbound_peer` is set, then one more block-relay-only
        peer each time its exponential timer comes due, once
        `start_extra_block_relay_peers` is set, then a feeler each time
        its own timer does, then, with eight full-relay peers, one more
        on a network none of them is on each time its own timer does. A
        timer is drawn again when it is picked, whatever the draw from
        the table then finds. `DownloadManager` drops an extra peer, or
        another, once it is connected, and `callbacks.version` a feeler
        as soon as it has answered.
        """
        # An inactive network leaves the anchors alone: `_pop_anchor`
        # would pop one and `_dial_one_draw` drop it at its
        # `network_active` gate.
        if (
            self.network_active
            and self.anchors
            and block_relay < self.max_outbound_block_relay
        ):
            return _Outbound.ANCHOR
        if full_relay < self.max_outbound_full_relay:
            return _Outbound.FULL_RELAY
        if block_relay < self.max_outbound_block_relay:
            return _Outbound.BLOCK_RELAY
        if self.try_new_outbound_peer:
            return _Outbound.FULL_RELAY
        now = clock.now()
        if self.start_extra_block_relay_peers and now > self._next_extra_block_relay:
            self._next_extra_block_relay = now + _exponential_delay(
                _EXTRA_BLOCK_RELAY_ONLY_PEER_INTERVAL
            )
            return _Outbound.BLOCK_RELAY
        if now > self._next_feeler:
            self._next_feeler = now + _exponential_delay(_FEELER_INTERVAL)
            return _Outbound.FEELER
        if (
            full_relay
            == self.max_outbound_full_relay
            == _MAX_OUTBOUND_FULL_RELAY_CONNECTIONS
            and now > self._next_extra_network_peer
            and self._maybe_pick_preferred_network()
        ):
            self._next_extra_network_peer = now + _exponential_delay(
                _EXTRA_NETWORK_PEER_INTERVAL
            )
            return _Outbound.NETWORK
        return None

    def _maybe_pick_preferred_network(self) -> bool:
        """Pick a network no manual or full-relay peer is on, if there is one.

        Core's `MaybePickPreferredNetwork`: the reachable networks in a
        random order, the first with no `MANUAL` or `OUTBOUND_FULL_RELAY`
        connection and an address in the table, which `holds_network`
        answers as `addrman.Size(net) != 0` does. IPv4 and IPv6 are the
        networks this node reaches, `_REACHABLE_NETWORKS`, here each with
        its `CNetAddr::GetNetwork` name too, which the counts are keyed on.
        """
        counts = self.network_conn_counts()
        networks = [
            (BIP155Network.IPV4, Network.IPV4),
            (BIP155Network.IPV6, Network.IPV6),
        ]
        secrets.SystemRandom().shuffle(networks)
        for network_id, network in networks:
            if not counts[network] and self.peer_db.holds_network(network_id):
                self._preferred_network = network
                return True
        return False

    def network_conn_counts(self) -> Counter[Network]:
        """Core's `m_network_conn_counts`: the manual and full-relay peers.

        Every `MANUAL` and `OUTBOUND_FULL_RELAY` connection held, pending
        ones included, counted under `CNetAddr::GetNetwork`.
        """
        with self._connections_lock:
            connected = (
                *self.connections.values(),
                *self.pending_connections.values(),
            )
        return Counter(
            get_network(conn.address)
            for conn in connected
            if not (conn.inbound or conn.block_relay or conn.feeler or conn.addr_fetch)
        )

    def _passed_over(
        self, address: NetworkAddressV2, tries: int, now: float, *, feeler: bool
    ) -> bool:
        """Answer whether `ThreadOpenConnections` draws again past `address`.

        A feeler's draw is held to `MayHaveUsefulAddressDB` where any
        other is held to `HasAllDesirableServiceFlags`, as in Core's loop.
        Its four `continue`s after the network-group one, in its order
        (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
        Its invalid-or-local `break`, between the two, is the caller's,
        which reads `local_addresses`; an invalid address never reaches
        it, `_storable` keeping out of the table every address
        `IsRoutable` refuses. Its unreachable-network `continue` is not
        here: `address_sampler` draws IPv4 and IPv6 addresses alone.
        """
        last_try = self.peer_db.last_try(address)
        if now - last_try < RECENT_TRY_SECONDS and tries < _RECENT_TRY_DRAWS:
            return True
        if feeler:
            if not _may_have_useful_address_db(address):
                return True
        elif not has_all_desirable_services(self.node, address.services):
            return True
        if self._v1_only(address):
            return True
        # Core's `IsIPv4() || IsIPv6()` holds of every draw, as above
        if tries < _BAD_PORT_DRAWS and address.port in BAD_PORTS:
            return True
        return self._added_node(address)

    def _added_node(self, address: NetworkAddressV2) -> bool:
        """Core's `AddedNodesContain`: a `-addnode` value names `address`.

        Compared as text, as Core compares `ToStringAddr` and
        `ToStringAddrPort`: a value without a port names the host on
        every port, and one with a port names that endpoint alone.
        `_added_peers_lock` is taken for the one read,
        `_ADDED_NODES_BOUND` applied to its current size rather than one
        fixed at startup, since `add_added_peer`/`remove_added_peer`
        grow and shrink it at runtime (btclib-org/btclib-node#1350).
        """
        with self._added_peers_lock:
            added = tuple(self._added_peers)
        if not added or len(added) >= _ADDED_NODES_BOUND:
            return False
        endpoint = network_address(address)
        with_port = ip_and_port(str(endpoint.ip), endpoint.port)
        host = with_port.rsplit(":", 1)[0].removeprefix("[").removesuffix("]")
        return host in added or with_port in added

    async def _open_manual(
        self, dest: str, default_port: int, *, use_v2transport: bool
    ) -> None:
        """Dial a `-connect` or `-addnode` peer, logging what it raises.

        Both loops below run as their own standing task
        (`run`, below), never awaited by anything else, so an unguarded
        raise here would end whichever loop it reached rather than only
        this one dial -- the same reasoning `_process_addr_fetch`
        already gives for its own `try`.
        """
        try:
            await self.async_connect_host(
                dest, default_port, use_v2transport=use_v2transport
            )
        except Exception:
            self.logger.exception("Exception occurred")

    async def _open_connect_peers(self) -> None:
        """Dial every `-connect` peer in turn, forever, as Core's loop does.

        `ThreadOpenConnections`'s own `-connect` arm (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag): one pass dials each
        address in order -- `async_connect_host` passing over one
        already held, by `addr_name` -- with the sleeps the constants
        above name.
        """
        if not self._connect_peers:
            return
        port = self.node.chain.port
        passes = 0
        while True:
            for node_str in self._connect_peers:
                await self._open_manual(
                    node_str, port, use_v2transport=self.supports_v2transport()
                )
                await asyncio.sleep(_MANUAL_STEP * min(passes, _CONNECT_MAX_STEPS))
            await asyncio.sleep(_MANUAL_STEP)
            passes += 1

    def _has_added_peers(self) -> bool:
        """Answer whether the `-addnode` list holds anything right now.

        `_maybe_add_fixed_seeds`'s own read of Core's live
        `m_added_node_params.empty()` (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag), rather than a value
        fixed at startup: `add_added_peer` can fill an initially empty
        list at any later time (btclib-org/btclib-node#1350).
        """
        with self._added_peers_lock:
            return bool(self._added_peers)

    def _added_held(self) -> int:
        """Count the `-addnode` peers held, the `semAddnode` grants taken.

        A fresh read of `_added_peers` (locked) each time, never cached
        across a pass: `add_added_peer`/`remove_added_peer` can grow or
        shrink it between two calls, unlike `_connect_peers`, which
        `_open_connect_peers` reads as a fixed tuple. `_is_held`'s own
        literal/name split, not the raw string against `addr_name`
        alone: a literal-IP spec is held by its resolved address, held
        by any route, the same as `_open_added_peers`' own filter below
        (btclib-org/btclib-node#1498).
        """
        with self._added_peers_lock:
            raw = tuple(self._added_peers)
        by_address, by_name = self._held_for_added()
        return sum(self._is_held(node_str, by_address, by_name) for node_str in raw)

    async def _open_added_peers(self) -> None:
        """Dial each `-addnode` peer not held, as Core's loop does.

        `ThreadOpenAddedConnections` (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag) over
        `GetAddedNodeInfo(include_connected=false)`: a `semAddnode`
        grant is free while fewer than `MAX_ADDNODE_CONNECTIONS` added
        peers are held, checked again before every dial in the pass so a
        peer that connects mid-pass counts at once, as Core's grant
        would; a dial that connects keeps its own grant, as Core moves
        the grant into the connection it made. No early return on an
        empty list: Core's own loop runs forever regardless, since
        `AddNode` can grow `m_added_node_params` at any later time, and
        so can `add_added_peer` here (btclib-org/btclib-node#1350).

        A value that resolves to nothing, a port that is no port
        included, is walked here rather than skipped: Core's own loop
        marks `tried` and spends a grant and this pass's 500ms step on a
        `vInfo` entry before `OpenNetworkConnection` ever resolves its
        `pszDest` (`ThreadOpenAddedConnections`, same sha), so the pass
        still waits `_ADDNODE_RETRY_TRIED` rather than
        `_ADDNODE_RETRY_IDLE` after it: a list of such values retries
        every minute, not every two seconds. Held by
        `_is_held`'s own literal/name split, a snapshot of each taken
        once per pass here -- unlike `_added_held`'s own fresh read on
        every dial below, where a peer that connects mid-pass has to
        count at once. A `-addnode` spec naming its own port reaches
        `addr_name` with that port on it (btclib-org/btclib-node#1493),
        which is why a literal-IP spec is held by its resolved address
        rather than by `addr_name` alone (btclib-org/btclib-node#1498).
        """
        while True:
            by_address, by_name = self._held_for_added()
            with self._added_peers_lock:
                raw = tuple(self._added_peers)
                v2 = dict(self._added_peers)
            port = self.node.chain.port
            tried = False
            for node_str in raw:
                if self._is_held(node_str, by_address, by_name):
                    continue
                if self._added_held() >= MAX_ADDNODE_CONNECTIONS:
                    break
                tried = True
                await self._open_manual(node_str, port, use_v2transport=v2[node_str])
                await asyncio.sleep(_MANUAL_STEP)
            # `ThreadOpenAddedConnections` drains `m_reconnections` too,
            # so an addr-fetch stuck on a slow name does not hold a retry
            # up; the pop under `_reconnections_lock` keeps two drains
            # from running one entry twice
            await self._perform_reconnections()
            await asyncio.sleep(_ADDNODE_RETRY_TRIED if tried else _ADDNODE_RETRY_IDLE)

    def _numeric_endpoint(self, node_str: str) -> tuple[Host, int] | None:
        """Core's `LookupNumeric` of `node_str`, `None` for no valid `CService`.

        No name is resolved: an IP address, an onion name or an I2P name
        is an address, and anything else is not, whatever its port.
        `AddNode` and `GetAddedNodeInfo` read `GetDefaultPort(node_str)`
        as its default port (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040,
        the v32.1 tag): `I2P_SAM31_PORT`, 0, for an I2P name given
        without a port, the chain's own for every other spec.
        """
        special = SpecialAddress.parse(node_str)
        i2p = special is not None and special.network == BIP155Network.I2P
        host, port = lookup_host_port(node_str, 0 if i2p else self.node.chain.port)
        # `lookup_host` strips one more pair of brackets than `Lookup`
        # does: `SplitHostPort` strips one and `LookupIntern` none, so
        # `[[1.2.3.4]]` is no address there (btclib-org/btclib-node#1292).
        if host.startswith("[") and host.endswith("]"):
            return None
        address = lookup_host(host)
        if address is None or not is_valid_host(address):
            return None
        return address, port

    def add_added_peer(self, node_str: str, *, use_v2transport: bool = False) -> bool:
        """Add `node_str` to the `-addnode` list, Core's own `AddNode`.

        `AddNode` (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
        tag) refuses a duplicate two ways: the identical string already
        held, or -- where both `node_str` and an existing entry name an
        address -- the same `LookupNumeric` resolution,
        `_numeric_endpoint` above. A name only ever matches the
        identical string already caught by the first check, so the
        second check fires between two specs naming an address, an
        onion or I2P one included, exactly where Core's does
        (btclib-org/btclib-node#1369). Returns whether `node_str` was
        added, `AddNode`'s own bool. `use_v2transport` is kept with it, as
        `AddedNodeParams` keeps it, for the dial loop.
        """
        resolved = self._numeric_endpoint(node_str)
        with self._added_peers_lock:
            if node_str in self._added_peers:
                return False
            if resolved is not None and any(
                self._numeric_endpoint(other) == resolved for other in self._added_peers
            ):
                return False
            self._added_peers[node_str] = use_v2transport
            return True

    def remove_added_peer(self, node_str: str) -> bool:
        """Remove `node_str` from the `-addnode` list, Core's `RemoveAddedNode`.

        Matched by the exact string alone, as Core's own loop over
        `m_added_node_params` is (`src/net.cpp`, same sha). Returns
        whether an entry was removed, `RemoveAddedNode`'s own bool.
        """
        with self._added_peers_lock:
            if node_str not in self._added_peers:
                return False
            del self._added_peers[node_str]
            return True

    async def _wait_for_seednode_peers(self) -> None:
        """Give `-seednode` up to `_SEEDNODE_TIMEOUT` before the DNS seeds.

        `ThreadDNSAddressSeed`'s own wait, ahead of its DNS-seed loop
        (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag): a
        no-op where `-seednode` was never given (`use_seednodes`, fixed
        for this manager's life once set at construction), otherwise
        polled every `_SEEDNODE_POLL_INTERVAL` until either
        `_SEED_OUTBOUND_CONNECTION_THRESHOLD` full-relay outbound peers
        are past their handshake or `_SEEDNODE_TIMEOUT` seconds have
        passed since this was entered -- Core's own two `break`s, timeout
        checked first each step, both read every poll rather than the
        wait being scheduled once for the full length
        (btclib-org/btclib-node#1461).
        """
        if not self.use_seednodes:
            return
        elapsed = 0.0
        while True:
            await asyncio.sleep(_SEEDNODE_POLL_INTERVAL)
            elapsed += _SEEDNODE_POLL_INTERVAL
            if elapsed > _SEEDNODE_TIMEOUT:
                return
            if self._full_outbound_count() >= _SEED_OUTBOUND_CONNECTION_THRESHOLD:
                return

    async def _dns_address_seed(self) -> None:
        """Ask the chain's DNS seeds on Core's own schedule, `-seednode` first.

        Ports `ThreadDNSAddressSeed` (`src/net.cpp`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag): `_wait_for_seednode_peers`
        above is this coroutine's own first step, Core's own `-seednode`
        wait sitting ahead of the DNS-seed loop in the one function.
        Once it returns, the chain's seeds are shuffled, then asked
        through `peer_db.query_dns_seed`, one
        seed at a time so this can wait between batches of
        `_DNS_SEEDS_TO_QUERY_AT_ONCE`. Every seed is asked at once under
        `-forcednsseed` or where `peer_db.size` starts at zero; otherwise
        each batch boundary re-reads `peer_db.size` only to decide
        whether to wait at all (Core's own `addrman.get().Size() > 0`),
        never to choose the wait's length -- that length is
        `_DNS_SEEDS_DELAY_MANY_PEERS` or `_DNS_SEEDS_DELAY_FEW_PEERS`,
        decided once from `peer_db.size` before the first seed is asked
        and fixed for the rest of this call, matching Core's own
        `const std::chrono::seconds seeds_wait_time` (declared once,
        above its own loop, same function). Each wait is slept in
        `_DNS_SEEDS_DELAY_FEW_PEERS`-second steps so that
        `_SEED_OUTBOUND_CONNECTION_THRESHOLD` full-relay outbound peers
        past their handshake end this coroutine early, whichever wait it
        is in. `run` (below) schedules this once, onto this loop; a
        seed `query_dns_seed` returns rather than `None` is queued as
        its own addr-fetch, on the chain's own port, for
        `_process_addr_fetch` (btclib-org/btclib-node#1284) -- Core
        queues it the same way (`AddAddrFetch(seed)`) rather than
        resolving the bare name here.
        """
        await self._wait_for_seednode_peers()
        seeds = list(self.node.chain.addresses)
        secrets.SystemRandom().shuffle(seeds)
        port = self.node.chain.port
        ask_all_at_once = self.force_dns_seed or self.peer_db.size == 0
        seeds_right_now = len(seeds) if ask_all_at_once else 0
        wait_duration = (
            _DNS_SEEDS_DELAY_MANY_PEERS
            if self.peer_db.size >= _DNS_SEEDS_DELAY_PEER_THRESHOLD
            else _DNS_SEEDS_DELAY_FEW_PEERS
        )
        for seed in seeds:
            if seeds_right_now == 0:
                seeds_right_now = _DNS_SEEDS_TO_QUERY_AT_ONCE
                if self.peer_db.size > 0:
                    wait = wait_duration
                    while wait > 0:
                        step = min(_DNS_SEEDS_DELAY_FEW_PEERS, wait)
                        await asyncio.sleep(step)
                        wait -= step
                        if (
                            self._full_outbound_count()
                            >= _SEED_OUTBOUND_CONNECTION_THRESHOLD
                        ):
                            return
            # Core's "hold off on querying seeds if P2P network
            # deactivated", ahead of every seed query, logged once and
            # polled once a second (`src/net.cpp`,
            # at bitcoin/bitcoin@f0de87f040, the v32.1 tag). A plain
            # poll of the flag `set_network_active` sets on `Node`'s
            # thread, where an `asyncio.Event` (ruff's ASYNC110) would
            # need that thread to signal this loop.
            if not self.network_active:
                self.logger.info(
                    "Waiting for network to be reactivated before querying DNS seeds."
                )
                while not self.network_active:  # noqa: ASYNC110
                    await asyncio.sleep(1)
            unanswered = await self.peer_db.query_dns_seed(seed)
            if unanswered is not None:
                self._addr_fetches.append((unanswered, port))
            seeds_right_now -= 1

    async def _process_addr_fetch(self) -> None:
        """Dial the addr-fetch queue's first entry, an addr-fetch connection.

        Core's `ProcessAddrFetch` (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040,
        the v32.1 tag): the entry leaves the queue whether or not it is
        dialled, as it does there, where the pop comes before the
        `CountingSemaphoreGrant<> grant(*semOutbound, /*fTry=*/true)`
        the dial is refused without. `ADDR_FETCH` has no per-type cap
        ("no limit for ADDR_FETCH because -seednode has no limit
        either", `src/net.cpp`, same sha) but takes a slot of the shared
        pool, so `reserve_automatic_slot` is asked before the dial.
        `async_connect_host`
        above is `ConnectNode`'s own resolve and dial of a `pszDest`,
        `addr_fetch=True` so a candidate that never connects is given
        up on quietly, `ADDR_FETCH` having no retry of its own
        (btclib-org/btclib-node#1284).

        Wrapped in its own `try`: `_open_addr_fetches`' own future, the
        caller below, is never awaited by anything (`run`, below), so an
        unguarded raise here would end that standing loop for the rest
        of this node's life rather than only this one addr-fetch pass --
        `manage_connections`'s own pinging and eviction run on a loop of
        their own (#1366) and are not at stake here.
        """
        if not self._addr_fetches:
            return
        dest, default_port = self._addr_fetches.popleft()
        if self.reserve_automatic_slot() is None:
            return
        try:
            await self.async_connect_host(
                dest,
                default_port,
                addr_fetch=True,
                use_v2transport=self.supports_v2transport(),
            )
        except Exception:
            self.logger.exception("Exception occurred")
        finally:
            self.release_automatic_slot()

    async def manage_connections(self) -> None:
        """Prune, maybe dump, maybe dial, sleep -- forever, every 0.1s.

        `_prune_stale_connections` pings or drops an idle peer every
        pass; `_maybe_dump_banlist` runs far less often;
        `_disconnect_if_inactive` repeats
        `set_network_active`'s own one-shot sweep every pass for as long
        as `network_active` stays false, its own docstring arguing why a
        one-shot call is not enough; `_maybe_dial_more_peers` dials one
        more only if this node still has room for it, and only every
        `_AUTOMATIC_DIAL_INTERVAL` -- `_AUTOMATIC_DIAL_INTERVAL`'s own
        comment is where that cadence is argued against Core's
        (btclib-org/btclib-node#1379), this loop's own faster sleep
        below being what every other step here still runs on. `-connect`
        and `-addnode` peers are dialled by loops of their own,
        `_open_connect_peers` and `_open_added_peers` (`run`, below),
        issue #651's own redial and #1316's replacement of the backoff
        it first shipped with; `_process_addr_fetch` is
        `_open_addr_fetches`' own standing loop, for the same reason
        (btclib-org/btclib-node#1366): an addr-fetch dial can resolve a
        hostname (a DNS seed subdomain or a `-seednode` value) before it
        ever reaches `dial`, and `getaddrinfo` and `dial` both run on
        this same loop, so a step here that awaited one directly would
        hold up every pass' `_prune_stale_connections` for as long as
        either took.
        """
        self._arm_dial_loop()
        while True:
            now = clock.now()
            steady = time.monotonic()
            self._prune_stale_connections(now)
            self._maybe_dump_banlist(steady)
            self._disconnect_if_inactive()
            # a pass is due on the steady clock, as Core's
            # `m_interrupt_net->sleep_for(500ms)` is, so a mock time held
            # or set back does not stop the dials
            if steady - self._last_dial_pass >= _AUTOMATIC_DIAL_INTERVAL:
                self._last_dial_pass = steady
                await self._maybe_dial_more_peers()
            await asyncio.sleep(0.1)

    async def _open_addr_fetches(self) -> None:
        """Dial the addr-fetch queue, one entry a pass, forever.

        `ProcessAddrFetch`'s own place in `ThreadOpenConnections`
        (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag):
        called once a pass, followed by the same 500ms
        (`_MANUAL_STEP`) sleep the constant is already named for. Its
        own standing task, scheduled from `run` beside
        `_open_connect_peers`/`_open_added_peers`, rather than a step
        inside `manage_connections`'s own loop -- `manage_connections`'s
        own docstring above argues why (btclib-org/btclib-node#1366).

        It also drains the v1 retries, `PerformReconnections`' place in
        the same Core loop, `_perform_reconnections` arguing why here.
        """
        while True:
            await self._process_addr_fetch()
            await self._perform_reconnections()
            await asyncio.sleep(_MANUAL_STEP)

    def _bind_one(
        self, family: socket.AddressFamily, host: str, port: int | None = None
    ) -> socket.socket:
        """Bind and listen on one address, synchronously.

        `port` is this manager's own where none is given.

        Not the coroutine below: a coroutine handed to
        `run_coroutine_threadsafe` runs on the loop's own thread, behind a
        `concurrent.futures.Future` nobody reads, so a bind failure inside
        one is an `OSError` that vanishes rather than one that reaches
        `run`'s caller (#88). Doing it here instead, before `run_forever`
        is ever called, means the same failure reaches `run` -- this
        thread's target -- which returns on it, so the thread ends
        rather than staying `is_alive()` over a listener that never came
        up, and `start_listener` answers that it is not listening.

        The `OSError` raised says which call failed, and why, in the words
        of Core's `CConnman::BindListenPort` (`src/net.cpp:3387-3453`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag): the message `run`
        keeps as `bind_error`.
        """
        # Core's `CService::ToStringAddrPort`, brackets around an IPv6 host
        address = f"[{host}]" if family == socket.AF_INET6 else host
        port = cast("int", self.port) if port is None else port
        address = f"{address}:{port}"
        try:
            server_socket = socket.socket(family, socket.SOCK_STREAM)
        except OSError as error:
            msg = (
                "Couldn't open socket for incoming connections (socket returned"
                f" error {network_error_string(error)})"
            )
            raise OSError(msg) from error
        try:
            reuse = (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._set_or_log(server_socket, reuse, "SO_REUSEADDR")
            if family == socket.AF_INET6:
                # Otherwise a dual-stack kernel hands this socket an
                # inbound v4 peer too, its address mapped into sixteen
                # octets the way #151 has this node refuse to keep
                # gossiped -- and `server` below has no unmapping of its
                # own to give such a connection the network id #151
                # would ask for. Core sets the same option on its own
                # "::" listener for the same reason (net.cpp,
                # at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
                v6only = (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                self._set_or_log(server_socket, v6only, "IPV6_V6ONLY")
                if sys.platform == "win32":
                    unrestricted = (
                        socket.IPPROTO_IPV6,
                        IPV6_PROTECTION_LEVEL,
                        PROTECTION_LEVEL_UNRESTRICTED,
                    )
                    self._set_or_log(
                        server_socket, unrestricted, "IPV6_PROTECTION_LEVEL"
                    )
            try:
                server_socket.bind(socket_address(ip_address(host), port))
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    msg = (
                        f"Unable to bind to {address} on this computer."
                        f" {CLIENT_NAME} is probably already running."
                    )
                else:
                    msg = (
                        f"Unable to bind to {address} on this computer (bind"
                        f" returned error {network_error_string(error)})"
                    )
                raise OSError(msg) from error
            try:
                server_socket.listen()
            except OSError as error:
                msg = (
                    "Listening for incoming connections failed (listen returned"
                    f" error {network_error_string(error)})"
                )
                raise OSError(msg) from error
            server_socket.settimeout(0.0)
        except OSError:
            # the caller never gets this socket to close: raising it
            # out of a coroutine nobody awaited (#88) is what let a
            # failed bind's fd outlive the exception in the first place
            server_socket.close()
            raise
        return server_socket

    def _set_or_log(
        self, server_socket: socket.socket, option: tuple[int, int, int], name: str
    ) -> None:
        """Set `option` (level, number, value), or log at info that it failed.

        `name` names the option in the line logged. Core logs the failure
        in these words and goes on.
        """
        try:
            server_socket.setsockopt(*option)
        except OSError as error:
            self.logger.info(
                "Error setting %s on socket: %s, continuing anyway",
                name,
                network_error_string(error),
            )

    def _listen_port(self) -> int:
        """Return `GetListenPort`: what local addresses are recorded at."""
        # set wherever `run` binds, which is where it calls this
        return listen_port(self.bind, self.whitebind, cast("int", self.port))

    def _add_local(
        self,
        host: Host,
        port: int,
        score: int,
        *,
        add_even_if_unreachable: bool = False,
    ) -> bool:
        """Keep `host` as one of this node's own addresses, as `AddLocal` does.

        `AddLocal` (`src/net.cpp:278-306`, at bitcoin/bitcoin@f0de87f040,
        the v32.1 tag) keeps a routable address, under `-discover=0` only
        a `LOCAL_MANUAL` one, and on a network this node does not reach
        only where `add_even_if_unreachable` is set. A known address takes
        the new port and a score one above the new one, where that is not
        lower than its own.

        Core logs the address only under `-logips`, which is off by
        default (`DEFAULT_LOGIPS`, `src/logging.h`, same sha). This node
        has no `-logips`, so it logs nothing here.
        """
        if not isinstance(host, SpecialAddress):
            host = ip_address(str(host).partition("%")[0])
        address = host_record(host, port)
        if not is_routable(address) or (not self.discover and score < LOCAL_MANUAL):
            return False
        if not (add_even_if_unreachable or self.is_reachable(address)):
            return False
        key = host_key(address)
        with self._local_lock:
            known = self.local_info.get(key)
            if known is None:
                self.local_info[key] = LocalService(host, port, score)
            elif score >= known.score:
                known.port = port
                known.score = score + 1
            self.local_addresses = frozenset(self.local_info)
        return True

    def seen_local(self, host: IPv4Address | IPv6Address) -> bool:
        """Raise the score of `host`, one of our own, as `SeenLocal` does.

        `SeenLocal` (`src/net.cpp`, at bitcoin/bitcoin@f0de87f040, the
        v32.1 tag) adds one to the score of a known address, by host
        alone, and answers whether it knew it. Called from `Node`'s
        thread: `local_info` is under `_local_lock` for that.
        """
        key = host_key(peer_address(str(host), 0))
        with self._local_lock:
            known = self.local_info.get(key)
            if known is None:
                return False
            known.score += 1
            return True

    def local_snapshot(self) -> dict[bytes, LocalService]:
        """Return a copy of `local_info` that no other thread changes."""
        with self._local_lock:
            return {key: replace(info) for key, info in self.local_info.items()}

    def _add_externalip(self) -> None:
        """Record every `-externalip` as a local address, as `AppInitMain` does.

        Each is looked up at `_listen_port` (`src/init.cpp:1861-1867`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag), as `cli` has already
        resolved it, and kept even on a network this node does not reach
        (bitcoin/bitcoin@8c87e32bd3): here an onion or I2P address. An
        address `AddLocal` refuses is skipped without a word, there as
        here. A value nothing resolves is refused as `cli` refuses it, in
        `_resolve_externalip`.
        """
        for position, value in enumerate(self.externalip, 1):
            service = lookup_service(value, self._listen_port())
            if service is None or not is_valid_host(service[0]):
                err_msg = (
                    "Cannot resolve -externalip address: '...' "
                    f"(value {position} of -externalip)"
                )
                raise ValueError(err_msg)
            self._add_local(*service, LOCAL_MANUAL, add_even_if_unreachable=True)

    def _discover(self) -> None:
        """Record this machine's routable addresses, as Core's `Discover` does.

        `AppInitMain` calls `Discover` (`src/net.cpp:3456-3466`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag) where `_should_discover`
        says so, never off `fListen`, which is why `run` below calls this
        off `self.discover` rather than off `self.listen`: an explicit
        `-discover=1` still records these addresses under `-listen=0`
        (btclib-org/btclib-node#1330). `self.discover` is itself Core's own
        soft `-discover=0` under `-listen=0` or `-externalip`
        (`Config.discover`'s own comment; this node has no `-proxy`). Each
        address goes to `AddLocal` at the listening port, which keeps a
        routable one on a reachable network; IPv4 and IPv6 are both
        reachable here. Core logs each address kept only under `-logips`,
        as `_add_local` says.
        """
        port = self._listen_port()
        for ip in local_addresses():
            self._add_local(ip, port, LOCAL_IF)

    def _should_discover(self) -> bool:
        """Return whether `run` calls `_discover`, Core's `should_discover`.

        `AppInitMain` (`src/init.cpp:2290-2313`, at bitcoin/bitcoin@f0de87f040,
        the v32.1 tag) discovers where no `-bind` or `-whitebind` is given,
        or where one of them, an `=onion` one apart, is `0.0.0.0` or `::`,
        as `CNetAddr::IsBindAny` reads it. A value that does not parse
        raises as `_bind` would.
        """
        if not (self.bind or self.whitebind):
            return True
        port = cast("int", self.port)
        binds = (
            parse_bind(value, port, position=position)
            for position, value in enumerate(self.bind, 1)
        )
        hosts = [
            *(address.host for address in binds if not address.onion),
            *(
                parse_whitebind(value, position=position).host
                for position, value in enumerate(self.whitebind, 1)
            ),
        ]
        return any(
            not isinstance(host, SpecialAddress) and not any(host.packed)
            for host in hosts
        )

    def _bind(self) -> list[socket.socket]:
        """Bind every listener this node has, the IPv4 one required.

        The IPv6 one is not: a host with no IPv6 route or with it turned
        off at the kernel fails the bind above, and that is not this
        node's own defect to end `run` on, unlike a taken IPv4 port.
        Core's `InitBinds` treats its own "::" the same way -- "Don't
        consider errors to bind on IPv6 '::' fatal because the host OS
        may not have IPv6 support" (net.cpp, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag) -- while a failure to
        bind "0.0.0.0" is `BF_REPORT_ERROR` there too.

        With a `-bind` or a `-whitebind` it is those addresses alone that
        are bound, as `InitBinds` has it, each required: a failure of any
        ends `run`, the sockets already bound closed. Without either, the
        loopback `=onion` listener `default_onion_bind` names comes first,
        as there, and is required too (btclib-org/btclib-node#1666). A
        connection an `=onion` listener accepts is tagged `inbound_onion`
        (btclib-org/btclib-node#1644).
        """
        if self.bind or self.whitebind:
            sockets = self._bind_given()
        else:
            onion = default_onion_bind(cast("int", self.port))
            sockets = [self._bind_one(socket.AF_INET, str(onion.host), onion.port)]
            self._onion_binds.add((onion.host, onion.port))
            try:
                # All interfaces, by design: a P2P listener accepts
                # inbound peers from anywhere.
                sockets.append(self._bind_one(socket.AF_INET, "0.0.0.0"))  # noqa: S104
            except OSError:
                sockets[0].close()
                raise
            try:
                sockets.append(self._bind_one(socket.AF_INET6, "::"))
            except OSError:
                self.logger.info("No IPv6 P2P listener on port %s", self.port)
        # kept ahead of `listening`, which is what a waiting thread reads
        # them after (btclib-org/btclib-node#1325)
        self._server_sockets = sockets
        self.listening.set()
        self.ever_listened.set()
        return sockets

    def _bind_given(self) -> list[socket.socket]:
        """Bind each `-bind` and `-whitebind` address, as `CConnman::Bind` does.

        In `InitBinds`' order: the plain binds, the `-whitebind` ones, the
        `=onion` ones. With no `-bind`, the default `=onion` one is the
        last, as `AppInitMain` adds it. A bound address `AddLocal` keeps
        is recorded at `LOCAL_BIND` unless it is tagged `=onion`, which
        `BF_DONT_ADVERTISE` keeps out, or grants `noban`.
        """
        port = cast("int", self.port)
        binds = sorted(
            (
                (parse_bind(value, port, position=position), value, position)
                for position, value in enumerate(self.bind, 1)
            ),
            key=lambda item: item[0].onion,
        )
        whitebound = [
            (parse_whitebind(value, position=position), value, position)
            for position, value in enumerate(self.whitebind, 1)
        ]
        addresses: list[tuple[BindAddress | WhitebindAddress, str]] = [
            *(
                (address, _shown_listen_address(value, position, "bind", address))
                for address, value, position in binds
                if not address.onion
            ),
            *(
                (
                    address,
                    _shown_listen_address(value, position, "whitebind", address),
                )
                for address, value, position in whitebound
            ),
            *(
                (address, _shown_listen_address(value, position, "bind", address))
                for address, value, position in binds
                if address.onion
            ),
        ]
        if not self.bind:
            onion = default_onion_bind(port)
            addresses.append((onion, service_text(onion.host, onion.port)))
        sockets: list[socket.socket] = []
        try:
            for address, shown in addresses:
                host = address.host
                if isinstance(host, SpecialAddress):
                    # Core's `BindListenPort`, for an address with no sockaddr
                    err_msg = f"Bind address family for {shown} not supported"
                    raise OSError(err_msg)  # noqa: TRY301
                family = (
                    socket.AF_INET if isinstance(host, IPv4Address) else socket.AF_INET6
                )
                listener = self._bind_one(family, str(host), address.port)
                sockets.append(listener)
                if isinstance(address, WhitebindAddress):
                    self._listener_permissions[listener] = address.flags
                    if self.discover and NetPermissionFlags.NO_BAN not in address.flags:
                        self._add_local(host, address.port, LOCAL_BIND)
                elif address.onion:
                    self._onion_binds.add((host, address.port))
                elif self.discover:
                    self._add_local(host, address.port, LOCAL_BIND)
        except OSError:
            for server_socket in sockets:
                server_socket.close()
            raise
        return sockets

    def start_listener(self) -> bool:
        """Start this thread, and answer whether it came up as `-listen` asked.

        Blocks until `run` has bound its listener, failed to, or skipped
        it under `-listen=0`, and answers False only for the failure:
        what `Node.run` turns into Core's "Failed to listen on any port",
        where `start` alone would leave the node running with neither a
        listener nor the dialling `run` schedules only after the bind.
        A `bind_error` is a failure under `-listen=0` too, where `run`
        ended on an `-externalip` it could not read. `cli` refuses that
        ahead of any manager, as Core does before `CConnman::Start`, so
        "Failed to listen on any port" follows it only for a `Config`
        built by hand.
        """
        self.start()
        self._start_attempted.wait()
        if self.bind_error is not None:
            return False
        return not self.listen or self.listening.is_set()

    async def _accept_loop(
        self,
        server_socket: socket.socket,
        accepted: asyncio.Queue[
            tuple[socket.socket, tuple[str, int] | tuple[str, int, int, int]]
        ],
    ) -> None:
        """`server`'s own producer: one kernel accept at a time, queued.

        A unit test can land a connection directly in `accepted` --
        `P2pManager._accept_queues` is kept for exactly that, `server`'s
        own docstring says where -- and cover this loop's `OSError` arm
        by handing it a socket that only duck-types `.accept()`, without
        a live listener.

        `loop.sock_accept` retries a
        `BlockingIOError`/`InterruptedError` internally on both loop
        families this node runs on (a selector loop's own reader
        callback, a Windows Proactor loop's overlapped `AcceptEx`) and
        raises anything else -- `ECONNABORTED` being the ordinary way, a
        peer resetting the connection between the kernel reporting it
        readable and the accept reaching it -- which is what the `except
        OSError` below answers.

        Where no descriptor is left, each failure is logged at info, as
        Core logs it, and the accept tried again `_ACCEPT_RETRY_DELAY`
        seconds later, until one succeeds.

        `accept` can answer no address: on macOS it does for an IPv6
        peer that reset before the accept. Core's
        `CConnman::AcceptConnection` (`src/net.cpp:1773`, at
        bitcoin/bitcoin@f0de87f040, the v32.1 tag) warns "Unknown socket
        family" and goes on with the address unset, `[::]:0`, and so
        does this loop (btclib-org/btclib-node#1981). `server` reads a
        host and a port off every address it takes.

        `sock_accept`'s own internal future is already resolved with
        that exception by the time this coroutine's `await` reaches it
        where the failure is synchronous rather than a readiness wait --
        an unbound or otherwise permanently broken socket being the
        degenerate case -- so nothing suspends this task between one
        attempt and the next unless something makes it: the `sleep(0)`
        below is that yield, without which this loop would spin the
        thread's CPU core solid on such a socket and could never be
        cancelled, `Task.cancel` reaching a task only on its next step.
        """
        while True:
            try:
                sock, sockaddr = await asyncio.get_running_loop().sock_accept(
                    server_socket
                )
            except OSError as error:
                if error.errno in _OUT_OF_DESCRIPTORS:
                    self.logger.info(
                        "socket error accept failed: %s", network_error_string(error)
                    )
                    await asyncio.sleep(_ACCEPT_RETRY_DELAY)
                    continue
                self.logger.exception("Accepting an inbound connection failed")
                await asyncio.sleep(0)
                continue
            if not sockaddr:
                self.logger.warning("Unknown socket family")
                sockaddr = ("::", 0)
            sock.settimeout(0.0)
            accepted.put_nowait((sock, sockaddr))

    def _inbound_count(self) -> int:
        """How many of the inbound slots `max_inbound` allows are taken.

        Pending connections count: a peer short of `verack` holds its
        socket and its `Connection` as much as one past it, the same as
        Core counting every inbound `CNode` in `m_nodes` whether or not
        its handshake has finished. Locked for the reason
        `_maybe_dial_more_peers`'s own count is.
        """
        with self._connections_lock:
            return sum(
                conn.inbound
                for conn in (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
            )

    def _attempt_to_evict_connection(
        self, *, evict_tx_relay_peer_only: bool = False, protect_peer: int | None = None
    ) -> bool:
        """Disconnect one inbound peer to make room, and say whether one went.

        Core's `CConnman::AttemptToEvictConnection` (`src/net.cpp`,
        at bitcoin/bitcoin@f0de87f040 -- v32.1, the release
        `integration-bitcoind.yml` pins): a candidate for every connection
        not already closing, pending ones included, but `protect_peer`
        and, where `evict_tx_relay_peer_only` holds, any that relays no
        transactions; `select_node_to_evict` keeps the outbound ones out.
        The peer chosen leaves through `remove_connection`, the same drop
        `_prune_stale_connections` uses.
        """
        with self._connections_lock:
            conns = {
                conn.id: conn
                for conn in (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
                if conn.status < P2pConnStatus.Closed
                and conn.id != protect_peer
                and (not evict_tx_relay_peer_only or _relays_txs(conn))
            }
        evict_id = select_node_to_evict(_eviction_candidate(c) for c in conns.values())
        if evict_id is None:
            return False
        endpoint = network_address(conns[evict_id].address)
        self.logger.log_debug(
            "net",
            "selected inbound connection for eviction, disconnecting peer=%d"
            " peeraddr=%s",
            evict_id,
            ip_and_port(str(endpoint.ip), endpoint.port),
        )
        self.remove_connection(evict_id)
        return True

    def evict_tx_peer_if_full(self, protect_peer: int | None = None) -> bool:
        """Evict a transaction-relaying inbound peer past their share.

        Core's `CConnman::EvictTxPeerIfFull` (`src/net.cpp`,
        at bitcoin/bitcoin@f0de87f040 -- v32.1, the release
        `integration-bitcoind.yml` pins): where more inbound peers not
        already closing relay transactions than `max_inbound_full_relay`
        allows, one of them other than `protect_peer` is evicted.
        Answers false only where one had to go and none could;
        `callbacks.version` then drops its own peer.
        """
        with self._connections_lock:
            tx_inbound_peers = sum(
                conn.inbound and _relays_txs(conn)
                for conn in (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
                if conn.status < P2pConnStatus.Closed
            )
        if tx_inbound_peers > self.max_inbound_full_relay:
            return self._attempt_to_evict_connection(
                evict_tx_relay_peer_only=True, protect_peer=protect_peer
            )
        return True

    async def server(
        self, loop: asyncio.AbstractEventLoop, server_socket: socket.socket
    ) -> None:
        """Accept connections off `server_socket`, one `create_connection` each.

        Reads through `accepted`, an `asyncio.Queue` a task of its own,
        `_accept_loop`, fills -- rather than a bare
        `await loop.sock_accept(server_socket)` right here, which does
        not have the property the comment below argues for.
        """
        with server_socket:
            # The queue is what keeps a shutdown from discarding an
            # already-accepted socket reaching `server`'s own
            # consumption below: an item lands in its deque through
            # `put_nowait`, a plain call rather than an await, so
            # nothing this coroutine's own suspension on
            # `accepted.get()` is cancelled out of can ever lose an item
            # already there -- the `finally` closes whatever is left in
            # it on whichever pass reaches this task
            # (btclib-org/btclib-node#386).
            #
            # `_accept_loop` itself has no such protection:
            # `loop.add_reader`, whose reader callback is never itself a
            # `Task.cancel` target, is not implemented by Windows' own
            # default Proactor loop (btclib-org/btclib-node#430) -- so
            # accepting goes through a task awaiting `loop.sock_accept`,
            # and that task is reachable by `stop`'s own blanket sweep
            # over `asyncio.all_tasks` (#312): `Task.cancel` cannot
            # cancel a future that is already done, so a cancel landing
            # in the narrow window between the kernel resolving one
            # `sock_accept` and `_accept_loop`'s own next step still
            # throws `CancelledError` in regardless, before that socket
            # ever reaches `put_nowait`. CPython's own reference
            # counting is what bounds the cost of that window rather
            # than eliminating it: nothing else holds the discarded
            # socket once its frame unwinds, so it is closed by its own
            # `__del__` -- a `ResourceWarning`, not a leaked descriptor
            # -- in place of the graceful close `finally` gives every
            # item that did reach the queue. A peer that dials in that
            # exact instant of shutdown loses the connection it just
            # opened; nothing during ordinary operation reaches this
            # window at all, `_accept_loop` never otherwise stopping.
            accepted: asyncio.Queue[
                tuple[socket.socket, tuple[str, int] | tuple[str, int, int, int]]
            ] = asyncio.Queue()
            self._accept_queues[server_socket] = accepted
            accept_task = loop.create_task(self._accept_loop(server_socket, accepted))
            try:
                while True:
                    sock, sockaddr = await accepted.get()
                    # two fields for an AF_INET peer, four for an
                    # AF_INET6 one -- the flow info and the scope id
                    # BIP155 has nowhere to carry either,
                    # `query_dns_seed`'s own sockaddr comment being
                    # where that is argued. `sockaddr_scope` below
                    # keeps the scope id, for `getpeerinfo`.
                    address = peer_address(*sockaddr[:2])
                    # `CreateNodeFromAcceptedSocket`'s `inbound_onion`: the
                    # accepted socket's own address, concrete where the
                    # listener is bound to every interface, is looked up
                    # in `m_onion_binds` (`GetBindAddress`, same sha)
                    # `[:2]` drops the flow info and scope id of an
                    # AF_INET6 address, as `sockaddr[:2]` above does.
                    bound = cast("tuple[str, int]", sock.getsockname()[:2])
                    inbound_onion = (
                        ip_address(bound[0]),
                        bound[1],
                    ) in self._onion_binds
                    # Core's `CreateNodeFromAcceptedSocket` (`src/net.cpp`,
                    # at bitcoin/bitcoin@f0de87f040, the v32.1 tag), on one
                    # count of the inbound peers: `fNetworkActive` false
                    # refuses every accepted socket outright, ahead of the
                    # ban check below -- that function's own order, the
                    # network-active read sitting above its own `banned`
                    # read. Past that, a banned host is refused outright, a
                    # discouraged host once one more peer would fill the
                    # inbound share, unless `-whitelist` grants it `NO_BAN`;
                    # past that share an inbound peer is
                    # evicted to make room, and only where every candidate
                    # is protected is the new peer refused. Every refusal
                    # comes before `create_connection` builds anything.
                    if not self.network_active:
                        endpoint = network_address(address)
                        self.logger.log_debug(
                            "net",
                            "connection from %s dropped: not accepting new connections",
                            ip_and_port(str(endpoint.ip), endpoint.port),
                        )
                        sock.close()
                        continue
                    granted = self._listener_permissions.get(server_socket)
                    permissions = self.whitelist.flags(
                        None if inbound_onion else address,
                        inbound=True,
                        granted=granted,
                    )
                    no_ban = NetPermissionFlags.NO_BAN in permissions
                    if not no_ban and self.ban_man.is_peer_banned(address):
                        endpoint = network_address(address)
                        self.logger.log_debug(
                            "net",
                            "connection from %s dropped (banned)",
                            ip_and_port(str(endpoint.ip), endpoint.port),
                        )
                        sock.close()
                        continue
                    inbound = self._inbound_count()
                    discouraged = self.is_discouraged(address)
                    if not no_ban and discouraged and inbound + 1 >= self.max_inbound:
                        endpoint = network_address(address)
                        self.logger.log_debug(
                            "net",
                            "connection from %s dropped (discouraged)",
                            ip_and_port(str(endpoint.ip), endpoint.port),
                        )
                        sock.close()
                        continue
                    if (
                        inbound >= self.max_inbound
                        and not self._attempt_to_evict_connection()
                    ):
                        self.logger.log_debug(
                            "net",
                            "failed to find an eviction candidate"
                            " - connection dropped (full)",
                        )
                        sock.close()
                        continue
                    self.create_connection(
                        sock,
                        address,
                        inbound=True,
                        prefer_evict=discouraged,
                        scope_id=sockaddr_scope(sockaddr),
                        local_address=bound,
                        inbound_onion=inbound_onion,
                        granted=granted,
                        # the v2 transport falls back to v1 on its own where
                        # -v1transport allows, as Core's always does
                        use_v2transport=self.supports_v2transport(),
                    )
            finally:
                # Already cancelled directly by `stop`'s own sweep
                # whenever that is how this task ends too -- both are in
                # the same `asyncio.all_tasks` snapshot -- so this is for
                # the caller that cancels `server` alone, such as a test
                # exercising it outside `stop`, where nothing else would
                # ever join this task.
                accept_task.cancel()
                with suppress(asyncio.CancelledError):
                    await accept_task
                del self._accept_queues[server_socket]
                while not accepted.empty():
                    accepted.get_nowait()[0].close()

    def _report_server_failure(self, future: Future[None]) -> None:
        """Log what `server`'s own scheduled task ends on, loudly.

        `run` below schedules `server` through
        `run_coroutine_threadsafe` and never awaits the
        `concurrent.futures.Future` it returns -- deliberately, `server`
        running for this manager's whole lifetime rather than returning
        -- so without this callback an exception it raises before ever
        reaching its own accept loop is never logged at all: copying the
        task's state onto that future reads the task's exception, so
        asyncio's "Task exception was never retrieved" warning does not
        fire, and a `concurrent.futures.Future` nobody reads warns about
        nothing. `_bind` avoids the same shape by binding synchronously
        (`btclib-org/btclib-node#88`), which `server` cannot do, it
        being this manager's own listener for as long as it runs.

        `stop` ending this task on purpose is not logged. A task that
        ends on a `CancelledError`, whether `Task.cancel()` threw it in
        or the coroutine raised one of its own, is cancelled, and
        `future` with it, so `future.exception()` raises
        `concurrent.futures.CancelledError` -- the `with suppress`
        below. The `isinstance` check keeps an `asyncio.CancelledError`
        held as `future`'s exception from being logged as a failure;
        `run_coroutine_threadsafe` never stores one there, only a
        `Future` given one through `set_exception` holds it.
        """
        with suppress(CancelledError):
            exc = future.exception()
            if exc is not None and not isinstance(exc, asyncio.CancelledError):
                self.logger.error("P2P listener's accept loop ended", exc_info=exc)

    @override
    def run(self) -> None:
        loop = self.loop
        # Core's own `-listen=0`: no bind, no accept, outbound dialling
        # untouched -- `_bind`'s own listener socket is the only thing
        # this skips, `manage_connections` and the dial loop below both
        # running on this same loop regardless of whether `_bind` below
        # ever ran. `_discover` is gated on `self.discover` and
        # `_should_discover`, not on `self.listen`: Core never calls
        # `Discover()` off `fListen` (`_discover`'s own docstring).
        server_sockets: list[socket.socket] = []
        # Core's own warning, logged as it builds the options
        # `CConnman::Start` takes (`src/init.cpp:2196-2203`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag), once for each empty
        # `-addnode` value `Config` left out
        for _ in range(self.node.config.addnode_empty):
            self.logger.warning("Ignoring empty -addnode value")
        try:
            self.logger.info("Starting P2P manager")
            asyncio.set_event_loop(loop)
            self._add_externalip()
            if self.discover and self._should_discover():
                self._discover()
            if self.listen:
                server_sockets = self._bind()
        except (OSError, ValueError) as error:
            # `start_listener` reads the failure off `listening`, so it
            # is not raised into `threading.excepthook` as well; nothing
            # is scheduled, as Core's `CConnman::Start` returns before
            # starting any of its threads
            self.bind_error = str(error)
            self.logger.exception(self.bind_error)
            return
        finally:
            self._start_attempted.set()
        # `CConnman::Start`'s own order: past the bind, before any
        # connection is opened
        if self.use_addrman_outgoing:
            with self._anchors_lock:
                self.anchors = read_anchors(
                    self._anchors_path, self.node.chain.magic, self.logger.info
                )
                del self.anchors[MAX_BLOCK_RELAY_ONLY_ANCHORS:]
                if self.network_active:
                    self.logger.info(
                        "%i block-relay-only anchors will be tried for connections.",
                        len(self.anchors),
                    )
        self._addresses_initialized = True
        if self.use_dns_seed:
            asyncio.run_coroutine_threadsafe(self._dns_address_seed(), loop)
        # Core's own log line
        # (`src/init.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
        # tag): `-connect=0` alone dials nobody but is still the
        # `-connect` arm, so this checks `node.config.connect`'s own
        # truthiness rather than `connect_given`, the same distinction
        # `Config`'s own field comment draws.
        if self.node.config.connect and self.use_seednodes:
            self.logger.info("-seednode is ignored when -connect is used")
        for server_socket in server_sockets:
            asyncio.run_coroutine_threadsafe(
                self.server(loop, server_socket), loop
            ).add_done_callback(self._report_server_failure)
        now = clock.now()
        # Core's `start + rand_exp_duration(...)`, drawn as
        # `ThreadOpenConnections` starts.
        self._next_extra_block_relay = now + _exponential_delay(
            _EXTRA_BLOCK_RELAY_ONLY_PEER_INTERVAL
        )
        self._next_feeler = now + _exponential_delay(_FEELER_INTERVAL)
        self._next_extra_network_peer = now + _exponential_delay(
            _EXTRA_NETWORK_PEER_INTERVAL
        )
        asyncio.run_coroutine_threadsafe(self.manage_connections(), loop)
        # Core's `CConnman::Start` starts `ThreadOpenAddedConnections`
        # and then `ThreadOpenConnections` (`src/net.cpp`,
        # at bitcoin/bitcoin@f0de87f040, the v32.1 tag); these are their
        # standing tasks, each its own coroutine rather than a thread,
        # never awaited by anything here -- `stop`'s own sweep of
        # `asyncio.all_tasks` is what ends them.
        asyncio.run_coroutine_threadsafe(self._open_added_peers(), loop)
        asyncio.run_coroutine_threadsafe(self._open_connect_peers(), loop)
        asyncio.run_coroutine_threadsafe(self._open_addr_fetches(), loop)
        loop.run_forever()

    def stop(self) -> None:
        """Stop this manager's own loop, then every connection and task on it.

        The comment below is the whole of what makes `stop_handle`
        itself safe to cancel unconditionally, on any of the three ways
        `run` above can have left this loop by the time `join` returns.
        """
        stop_handle = self.loop.call_soon_threadsafe(self.loop.stop)
        # `join` blocks this thread without spinning it, the way
        # `Node.stop` already waits on itself with `self.join`. Guarded
        # on `is_alive`, since `Node.run` calls this unconditionally --
        # a node with `p2p_port` unset never calls `start`, and `join`
        # on a thread that was never started raises.
        if self.is_alive():
            self.join()
        self._dump_anchors()
        # Core's `StopNodes` clears `m_reconnections`
        with self._reconnections_lock:
            self._reconnections.clear()
        # Core's `StopNodes` finalizes every node it still holds
        for conn in tuple(self.connections.values()):
            self._finalize(conn)
        # `stop_handle.cancel()` is what makes every
        # `run_until_complete` below safe, on any loop this method could
        # possibly be handed -- not one more guard clause alongside
        # `self.ident` and `pending`: guard clauses alone leave gaps
        # (#362, #368, #377, #380). The `call_soon_threadsafe` above
        # only *schedules* `loop.stop`; it is delivered --
        # `self._stopping` set, so `run_forever` returns after its
        # current pass -- only once something actually drives this
        # loop's `run_forever` far enough to reach it. Three things can
        # happen by the time `join` above returns:
        #
        # - This manager's own thread was running `run_forever` (the
        #   ordinary case) and delivered it there, exiting on its own.
        #   `join` already waited for exactly that, so the handle has
        #   already fired and is spent.
        # - This thread was never started at all (`self.ident is None`)
        #   -- `is_alive()` above is `False`, `join` is skipped, and
        #   nothing has ever driven this loop, so the handle is still
        #   sitting in its ready queue, undelivered.
        # - This thread was started and `run()` returned before ever
        #   reaching `run_forever` -- a bind failure being the ordinary
        #   way (btclib-org/btclib-node#353) -- so `self.ident is not
        #   None` even though `run_forever`, again, never ran: the
        #   handle is undelivered the same as the case above, which is
        #   exactly what defeated `self.ident is not None` as a guard
        #   (btclib-org/btclib-node#380).
        #
        # `Handle.cancel()` on a handle already delivered is specified as
        # a no-op -- there is nothing left to remove from a ready queue
        # already drained of it -- so calling it here unconditionally is
        # correct for the first case above and is what removes the
        # landmine outright for the other two, rather than merely
        # stepping past where it goes off once (#368) and leaving every
        # `run_until_complete` downstream of that first step still primed
        # to hit it (btclib-org/btclib-node#377): a task whose own
        # cancellation needs a second real step to unwind -- an `except
        # CancelledError` handler that awaits a fresh timer rather than
        # only an already-cancelled future -- is not owed anything by a
        # single guarded step, only by there being no leftover stop left
        # to answer at all. `RpcManager.stop` carries the identical fix,
        # for the identical reason (btclib-org/btclib-node#377,
        # btclib-org/btclib-node#380).
        stop_handle.cancel()
        # Only after join(), not before: `run()` above has now returned,
        # so nothing but this thread can still be adding to
        # `self.connections`/`self.pending_connections` --
        # `create_connection` is only ever reached from a coroutine on
        # this manager's own loop, and `promote_connection` and
        # `remove_connection`, which `Node`'s thread also reaches (the
        # latter through the `disconnectnode` RPC), cannot race a
        # `stop()` that same thread is itself blocked inside. A sweep
        # taken before join() would close whatever it snapshotted
        # correctly but could still miss a connection `server()`'s own
        # accept loop created in the window between `loop.stop` merely
        # being scheduled above and actually being delivered --
        # accepted, given a task, and never swept, since nothing before
        # join() would look again. Such a task reaches only the
        # cancellation below, which cannot close `Connection.client` for
        # it: `Task.cancel()` called before a task has run even once
        # skips the coroutine entirely, `run()`'s own `finally` included
        # (btclib-org/btclib-node#312).
        #
        # And a pass of each is not enough, because `run_until_complete`
        # runs the loop: a task this pass has not cancelled yet goes on
        # working while an earlier one is being drained. `server()` is
        # the one that matters -- it takes what the kernel left in the
        # listen backlog during that same window and hands it to
        # `create_connection`, which registers a connection the sweep has
        # already passed and gives it a task no snapshot taken before the
        # drain holds. Nothing closes that socket and nothing ends that
        # task, so `loop.close()` below leaves it pending at
        # `Connection.run`'s own `sock_recv` for the collector to report.
        # Cancelling every task before the loop is allowed to run again
        # is what answers that. Repeating the whole thing until the loop
        # has no tasks left is the postcondition stated outright rather
        # than argued from who is still able to call `create_connection`,
        # and it terminates because the accept loop is cancelled on the
        # first pass (btclib-org/btclib-node#312).
        while True:
            # Taken out of the tables first, as Core's `StopNodes` swaps
            # `m_nodes` out before it closes each node, so that
            # `Connection._close` drops none of them a second time: no
            # second `_finalize`, and no v1 retry queued past the clear
            # above.
            with self._connections_lock:
                held = (
                    *self.connections.values(),
                    *self.pending_connections.values(),
                )
                self.connections.clear()
                self.pending_connections.clear()
            for conn in held:
                conn.stop()
            pending = asyncio.all_tasks(self.loop)
            if not pending:
                break
            # No step of the loop first here. Such a step would let a
            # task sitting on an already-resolved future return normally
            # into `create_connection` before a direct cancel discarded
            # it, `Task.cancel` on a task whose own awaited future is
            # already done forcing `CancelledError` in on its next step
            # regardless of what the future already held
            # (btclib-org/btclib-node#312, btclib-org/btclib-node#353).
            # `server` has no such task to protect: what it accepts sits
            # in a queue, and `server`'s own consumption of that queue
            # is immune to that discard regardless of when the cancel
            # below reaches it (btclib-org/btclib-node#386).
            # `_accept_loop`'s own production side of the same queue is
            # not -- `server`'s own comment has the reason and the bound
            # on what it costs (btclib-org/btclib-node#430). Nor is the
            # step needed against a `RuntimeError` this loop could raise
            # running `pending`'s own already-scheduled tasks on a loop
            # whose `run_forever` never delivered this method's own
            # `loop.stop`: `stop_handle.cancel()` above prevents that
            # (btclib-org/btclib-node#377, btclib-org/btclib-node#380).
            #
            # every one of them before the loop is allowed to run again,
            # rather than cancelling and draining one at a time, which is
            # what leaves the accept loop live for the whole drain
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(asyncio.CancelledError):
                    self.loop.run_until_complete(task)
        # Closed here and not by `server`'s own `with server_socket:`,
        # which is skipped outright where `stop` arrives before that task
        # has taken a first step: the cancellation is then thrown into a
        # coroutine that has no frame yet, exactly as it is for
        # `Connection.run` above, so the `with` is never entered and the
        # socket is left listening. A node stopped that soon after
        # `start` is where that happens. A `with` block that did run
        # leaves nothing here for `close()` to do, a socket being closed
        # only once whichever call reaches it first
        # (btclib-org/btclib-node#312).
        for server_socket in self._server_sockets:
            server_socket.close()
        self.loop.close()
        # so that the flag says what its name says: a socket
        # closed here is not one anything should wait for
        self.listening.clear()
        self.logger.info("Stopping P2P Manager")

    def _block_relay_addresses(self) -> list[NetworkAddressV2]:
        """Return the first two block-relay-only peers held, pending included.

        Core's `GetCurrentBlockRelayOnlyConns`, in the order opened, cut
        to `MAX_BLOCK_RELAY_ONLY_ANCHORS` as its callers cut it.
        """
        with self._connections_lock:
            connected = (
                *self.connections.values(),
                *self.pending_connections.values(),
            )
        return [
            conn.address
            for conn in sorted(connected, key=lambda conn: conn.id)
            if conn.block_relay
        ][:MAX_BLOCK_RELAY_ONLY_ANCHORS]

    def _dump_anchors(self) -> None:
        """Write the block-relay-only peers held at shutdown to `anchors.dat`.

        Core's `StopNodes`, once `Start` got past its bind and under no
        `-connect`: `GetCurrentBlockRelayOnlyConns` takes every
        block-relay-only connection in `m_nodes`, pending ones included,
        in the order they were opened, and the first two are kept. The
        address is the one dialled, as `CNode::addr` is. While the
        network is inactive, `anchors` is written instead when it holds
        any (bitcoin/bitcoin#34213). A write that fails is logged, as
        `SerializeFileDB` logs it, and stops nothing.
        """
        if not (self._addresses_initialized and self.use_addrman_outgoing):
            return
        self._addresses_initialized = False
        anchors = self._block_relay_addresses()
        if not self.network_active:
            with self._anchors_lock:
                anchors = list(self.anchors) or anchors
            del anchors[MAX_BLOCK_RELAY_ONLY_ANCHORS:]
        try:
            dump_anchors(self._anchors_path, self.node.chain.magic, anchors)
        except OSError:
            self.logger.exception("Failed to write %s", ANCHORS_DATABASE_FILENAME)

    def send(self, msg: Payload, connection_id: int) -> None:
        """Send `msg` on `connection_id`, a no-op if that connection is gone."""
        # `.get()`, not `in` then `[...]`: `remove_connection` pops
        # from `connections` on this manager's own loop, off
        # `_prune_stale_connections`, every pass of `manage_connections`
        # -- a caller on `Node`'s own loop that passed the `in` and was
        # preempted before the subscript would otherwise see the
        # `KeyError` reach whatever called `send`. A connection missing
        # here means the peer is already gone by the time this runs, so
        # there is nothing to send it to and this is a no-op, the same
        # answer `download.py`'s own `_request_wanted_txs` gives a
        # `connections.get` that misses. btclib-org/btclib-node#359
        conn = self.connections.get(connection_id)
        if conn is not None:
            conn.send(msg)

    def broadcast_raw_transaction(self, tx: BtclibTx, fee: int) -> None:  # noqa: ARG002
        """Queue `tx` for the inv/getdata round trip, not a direct send.

        The comment below is where this, and `fee` going unread here,
        are argued.
        """
        # `DownloadManager.tx_download`'s own queue, rather than a push
        # of its own: a direct, unsolicited `Tx` to every peer the
        # instant this method is called would have been the one thing
        # that told apart a transaction of this node's own from one it
        # relayed -- the delay and the `inv`/`getdata` round trip are
        # what a relayed transaction gets, so a locally originated one
        # goes through them too. `getdata`'s own handler serves a `tx`
        # it finds in the mempool, so this call answers for what a peer
        # asks back only where the caller has already put it there --
        # `send_raw_transaction` (rpc/callbacks.py) does, before calling
        # this. btclib-org/btclib-node#141
        #
        # `fee` is accepted rather than read here: the same caller has
        # just recorded it in `node.mempool.add_tx(tx, fee)`, which is
        # where `tx_download`'s own BIP133 feefilter check
        # (`Mempool.meets_fee_rate`) reads it from, keyed by the same
        # wtxid this queues -- one record rather than a second copy of
        # it threaded through `received_txs` too. btclib-org/btclib-node#260
        self.node.download_manager.received_txs.append((None, tx.hash))

    def ping_all(self) -> None:
        """Send every connected peer a fresh `ping`, through `send_ping`.

        A peer at `BIP0031_VERSION` or below is sent one with no nonce.
        btclib-org/btclib-node#1204
        """
        for conn in self.connections.copy().values():
            conn.send_ping()

    def stop_all(self) -> None:
        """Stop every connection this manager holds, per the comment below."""
        # every socket this manager holds, handshake finished or not:
        # a peer mid-`verack` is still a peer to close on shutdown
        for conn in (
            *self.connections.copy().values(),
            *self.pending_connections.copy().values(),
        ):
            conn.stop()


def _relays_txs(conn: Connection) -> bool:
    """Answer Core's `CNode::m_relays_txs` for an inbound `conn`.

    The peer's `version` relay flag once that message has arrived, and
    false before it. It is read off `version_message` itself rather than
    `Connection.relay_tx`, which `callbacks.version` writes later, so a
    selection or a count landing between the two writes reads the flag
    and not `relay_tx`'s default. Core also sets it on a `filterload` or
    `filterclear`, and checks the share there too, but only where it
    offers `NODE_BLOOM`, dropping the peer otherwise. This node offers
    `NODE_BLOOM` to no peer, so it drops the peer on both
    (`callbacks.filterload`, `callbacks.filterclear`).
    """
    version_message = conn.version_message
    return version_message is not None and version_message.is_relay_requested


def _eviction_candidate(conn: Connection) -> EvictionCandidate:
    """Build the `NodeEvictionCandidate` Core builds for `conn`, where it can.

    Where a field of Core's has nothing here to be read from, it takes
    the value that protects nobody:

    - `fBloomFilter`: this node answers no BIP37 `filterload`.

    `m_relay_txs` is `_relays_txs`.
    """
    return EvictionCandidate(
        id=conn.id,
        connected=conn.connected_time,
        min_ping_time=conn.min_ping_time,
        last_block_time=conn.last_novel_block_time,
        last_tx_time=conn.last_novel_tx_time,
        relevant_services=conn.has_all_wanted_services,
        relay_txs=_relays_txs(conn),
        bloom_filter=False,
        keyed_net_group=conn.keyed_net_group,
        prefer_evict=conn.prefer_evict,
        is_local=is_local(conn.address),
        network=conn.connected_through_network,
        noban=NetPermissionFlags.NO_BAN in conn.permissions,
        inbound=conn.inbound,
    )


def _shown_listen_address(
    value: str,
    position: int,
    option: str,
    address: BindAddress | WhitebindAddress,
) -> str:
    """Return `address` as a refusal writes it, `'...'` where it may be a key.

    Core writes the address a value resolves to whole (`BindListenPort`,
    `src/net.cpp:3396`, at bitcoin/bitcoin@f0de87f040, the v32.1 tag),
    which writes an I2P host's label in lowercase base32: one that is a
    key is then a key written back. This writes the address whole only
    where `masked_address` keeps a `-bind` value whole, or
    `masked_permissioned_address` a `-whitebind` value, and `'...'` and
    the value's position otherwise, as the RPC bind lines of `rpc.manager`
    do for ISS 2566 (SECURITY.md, "Where this node departs from Bitcoin
    Core", ISS 2573).
    """
    # a `-whitebind` value may name permissions before `@`, which
    # `masked_address` does not read, so a permissioned address that holds
    # no key was written `'...'` (issue #2650)
    measure = (
        masked_permissioned_address
        if isinstance(address, WhitebindAddress)
        else masked_address
    )
    if measure(value) is None:
        return service_text(address.host, address.port)
    return f"'...' (value {position} of -{option})"
