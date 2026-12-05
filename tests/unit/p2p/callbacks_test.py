# Copyright (c) The btclib developers
# Distributed under the MIT software license, see the accompanying
# LICENSE file or https://opensource.org/license/mit for the full text.

"""What this node answers a peer with, message by message.

`main.handle_p2p` turns a callback that raises a `MisbehavingError` into a
disconnect, and `handle_p2p_handshake` does the same, so what a callback
raises over a message it dislikes is the difference between refusing the
message and losing the peer. The functional tests drive two cooperating
nodes, which is the path where every message is welcome; these are the rest.

`bitcoind` here is the release `integration-bitcoind.yml` pins.
"""

import math
import secrets
import socket
import threading
import time
from collections import defaultdict, deque
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn, cast, override

import pytest
from btclib import var_int
from btclib.amount import sats_from_btc
from btclib.block import Block, BlockHeader
from btclib.consensus import MAX_BLOCK_WEIGHT, HeadersSyncParams
from btclib.exceptions import BTClibException, BTClibValueError
from btclib.hashes import hash256
from btclib.p2p.address import Addr, NetworkAddress, ServiceFlags
from btclib.p2p.addrv2 import (
    AddrV2,
    BIP155Network,
    NetworkAddressV2,
    SendAddrV2,
    addr_entry,
)
from btclib.p2p.block_filters import (
    BlockFilterType,
    CFCheckpt,
    CFHeaders,
    CFilter,
    GetCFCheckpt,
    GetCFHeaders,
    GetCFilters,
)
from btclib.p2p.compact_blocks import (
    BlockTxn,
    CmpctBlock,
    GetBlockTxn,
    SendCmpct,
    reconstruct,
)
from btclib.p2p.data import BlockPayload as BlockMsg
from btclib.p2p.data import TxPayload as TxMsg
from btclib.p2p.handshake import Verack, Version
from btclib.p2p.headers_sync import HeadersSyncState, State
from btclib.p2p.inventory import (
    GetBlocks,
    GetData,
    GetHeaders,
    Headers,
    Inv,
    Inventory,
    InventoryType,
    NotFound,
)
from btclib.p2p.keepalive import Ping, Pong
from btclib.p2p.limits import (
    CFCHECKPT_INTERVAL,
    MAX_ADDR_TO_SEND,
    MAX_GETCFHEADERS_SIZE,
    MAX_GETCFILTERS_SIZE,
    MAX_HEADERS_RESULTS,
    MAX_INV_SZ,
    MAX_LOCATOR_SZ,
    PROTOCOL_VERSION,
)
from btclib.p2p.negotiation import Feature, FeeFilter, GetAddr, WtxidRelay
from btclib.script.witness import Witness

import btclib_node.p2p.address as address_module
import btclib_node.p2p.callbacks as cb
from btclib_node import clock
from btclib_node.chains import RegTest, SigNet
from btclib_node.chainstate import Chainstate
from btclib_node.chainstate.block_index import BlockStatus, calculate_work
from btclib_node.config import DEFAULT_MIN_RELAY_FEERATE, DEFAULT_TX_SEND_RATE
from btclib_node.constants import MIN_BLOCKS_TO_KEEP, NodeStatus, P2pConnStatus
from btclib_node.download import DownloadManager
from btclib_node.exceptions import (
    ChainstateInconsistencyError,
    MisbehavingError,
    MissingPrevoutError,
    NonStandardTxError,
    TxRejectedError,
)
from btclib_node.fee_estimator import FeeEstimator
from btclib_node.log import Logger
from btclib_node.main import MempoolCandidate, pre_verify_mempool_acceptance
from btclib_node.mempool import Mempool
from btclib_node.notify import Warnings
from btclib_node.p2p.address import (
    PeerDB,
    endpoint_key,
    host_key,
    peer_address,
    service_key,
)
from btclib_node.p2p.banman import BanMan, lookup_subnet
from btclib_node.p2p.block_availability import BlockAvailability
from btclib_node.p2p.callbacks import (
    MAX_BLOCKTXN_DEPTH,
    MAX_CMPCTBLOCK_DEPTH,
    addr,
    addrv2,
    advance_cfilters,
    advance_getdata,
    feature,
    feefilter,
    filteradd,
    filterclear,
    filterload,
    get_cfcheckpt,
    get_cfheaders,
    get_cfilters,
    getblocks,
    getblocktxn,
    getdata,
    getheaders,
    headers,
    inv,
    mempool,
    not_found,
    ping,
    pong,
    sendaddrv2,
    sendcmpct,
    sendheaders,
    settle_tx,
    tx,
    verack,
    version,
    wtxidrelay,
)
from btclib_node.p2p.callbacks import block as block_callback
from btclib_node.p2p.callbacks import (
    getaddr as answer_getaddr,
)
from btclib_node.p2p.chain_sync import (
    ChainSyncTimeoutState,
    disconnect_if_insufficient_work,
)
from btclib_node.p2p.compact_block import MostRecentBlock, compact_block
from btclib_node.p2p.connection import (
    AddrKnown,
    Connection,
    KnownTxInventory,
    PeerStats,
)
from btclib_node.p2p.manager import P2pManager
from btclib_node.p2p.permissions import NetPermissionFlags
from btclib_node.p2p.protocol_version import (
    BIP0031_VERSION,
    FEATURE_VERSION,
    MIN_PEER_PROTO_VERSION,
    SHORT_IDS_BLOCKS_VERSION,
    WTXID_RELAY_VERSION,
)
from btclib_node.p2p.raw_block import RawBlock
from btclib_node.p2p.tx_checks import TxChecks
from tests import (
    brute_force_nonce,
    build_block,
    debug_recorder,
    discourage_recorder,
    generate_coinbase,
    generate_random_chain,
    generate_random_header_chain,
    generate_random_transaction,
    generate_segwit_block,
    log_recorder,
)
from tests.conftest import unstarted_node_context
from tests.secret_free import assert_secret_free, chained
from tests.unit.download_test import a_conn, a_hash, make_manager, only
from tests.unit.download_test import a_version as a_services_version
from tests.unit.main_test import a_dusty_spend, locked_spend
from tests.unit.rolling_bloom_test import a_small_filter
from tests.unit.rpc.callbacks_test import a_node_holding, a_twin
from tests.unit.signet_test import _SIGNET_BLOCKS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from btclib.fee import FeeRate
    from btclib.tx.tx import Tx

    from btclib_node import Node
    from btclib_node.chains import Chain
    from btclib_node.chainstate.block_index import BlockIndex

# BIP155's table, for the networks these tests build an address of
_ADDRESS_SIZE = {
    BIP155Network.IPV4: 4,
    BIP155Network.IPV6: 16,
    BIP155Network.TORV3: 32,
}


def an_address(
    n: int = 0, network_id: BIP155Network = BIP155Network.IPV4
) -> NetworkAddressV2:
    """Build an active address of `network_id`, distinguished by `n`.

    Seen just now: an address the node would not serve is a different
    test, in tests/unit/p2p/address_test.py.
    """
    return NetworkAddressV2(
        timestamp=int(time.time()),
        services=0,
        network_id=network_id,
        address=n.to_bytes(_ADDRESS_SIZE[network_id], "big"),
        port=18444,
    )


def a_ban_man(*subnets: str) -> BanMan:
    """Build a ban list, in memory, banning each of `subnets` for a day."""
    ban_man = BanMan(None, Logger())
    for text in subnets:
        subnet = lookup_subnet(text)
        assert subnet is not None
        ban_man.ban(subnet)
    return ban_man


# `conn.addr_cache_key`'s own default here and in `another_conn` below:
# the two share this value, which is what makes the two-connection
# "close together" tests exercise one cache -- `a_different_cache_key`
# is what a test asking about two different keys passes instead.
_A_CACHE_KEY = (BIP155Network.IPV4, "127.0.0.1", 8333)


def a_different_cache_key() -> tuple[int, str, int]:
    """Return a key `_A_CACHE_KEY` never equals: a different local port."""
    return (BIP155Network.IPV4, "127.0.0.1", 8334)


def with_address_queue(conn: Any) -> Any:
    """Give the peer stand-in `Connection`'s own queue of addresses to send."""
    conn.next_addr_send = 0.0
    conn._addrs_to_send = []
    conn._addrs_to_send_lock = threading.Lock()
    conn.push_address = Connection.push_address.__get__(conn)
    conn._push_address = Connection._push_address.__get__(conn)
    conn.replace_addresses = Connection.replace_addresses.__get__(conn)
    conn.take_addresses = Connection.take_addresses.__get__(conn)
    return conn


def getaddr(node: Any, msg: bytes, conn: Any) -> None:
    """Run the `getaddr` callback, then the pass that sends what it queued."""
    answer_getaddr(node, msg, conn)
    P2pManager._send_queued_addrs(cast("P2pManager", None), conn, 1000.0)


def make_node(
    addresses: Sequence[NetworkAddressV2],
    *,
    prefer_addressv2: bool = False,
    discouraged: Sequence[NetworkAddressV2] = (),
    banned: Sequence[str] = (),
    inbound: bool = True,
    addr_cache_key: tuple[int, str, int] = _A_CACHE_KEY,
) -> tuple[Any, Any, list[Any]]:
    """Build a node whose `peer_db` knows `addresses`, and a peer stand-in.

    `is_discouraged` answers for the hosts of `discouraged`, and the ban
    list holds the subnets of `banned`. The peer is inbound by default,
    the only kind whose `getaddr` is answered.
    """
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    for address in addresses:
        peer_db.addresses.add(address)
    sent: list[Any] = []
    conn = with_address_queue(
        SimpleNamespace(
            prefer_addressv2=prefer_addressv2,
            send=sent.append,
            answered_getaddr=False,
            addr_relay_enabled=False,
            inbound=inbound,
            addr_cache_key=addr_cache_key,
            permissions=NetPermissionFlags.NONE,
            addr_known=AddrKnown(),
        )
    )
    keys = {host_key(address) for address in discouraged}
    node = SimpleNamespace(
        p2p_manager=SimpleNamespace(
            peer_db=peer_db,
            is_discouraged=lambda address: host_key(address) in keys,
            ban_man=a_ban_man(*banned),
        )
    )
    return node, conn, sent


def an_unsampled_table(
    self: PeerDB, max_addresses: int, max_pct: int
) -> list[NetworkAddressV2]:
    """Stand in for `PeerDB.get_addr`: the whole table, in no order."""
    return list(self.addresses)


def test_an_ipv4_address_is_answered_in_an_addr() -> None:
    """A `getaddr` from a peer that has not asked for addrv2 gets an `Addr`."""
    address = an_address()
    node, conn, sent = make_node([address])
    getaddr(node, b"", conn)
    (answer,) = sent
    assert isinstance(answer, Addr)
    assert answer.addresses == (addr_entry(address),)
    # and it survives the wire, which is what the network filter is for
    assert Addr.parse(answer.serialize()).addresses == answer.addresses


def test_a_peer_that_asked_for_addrv2_gets_addrv2() -> None:
    """A `getaddr` from a peer with `prefer_addressv2` gets an `AddrV2`."""
    address = an_address()
    node, conn, sent = make_node([address], prefer_addressv2=True)
    getaddr(node, b"", conn)
    (answer,) = sent
    assert isinstance(answer, AddrV2)
    assert answer.addresses == (address,)


def test_an_address_addr_version_1_cannot_carry_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An `Addr` answer to an addrv1 peer leaves out an address it cannot carry.

    An onion address has no addr version 1 entry to be built into, so
    one of them among the known addresses would cost the whole answer.
    The sample itself is a different test, below, so this patches it to
    the identity to isolate the addr-v1 filter it is testing.
    """
    monkeypatch.setattr(PeerDB, "get_addr", an_unsampled_table)
    onion = an_address(network_id=BIP155Network.TORV3)
    ipv4 = an_address()
    ipv6 = an_address(network_id=BIP155Network.IPV6)
    node, conn, sent = make_node([onion, ipv4, ipv6])
    getaddr(node, b"", conn)
    (answer,) = sent
    # ipv6 is carried by addr version 1, and only the network id says so
    assert set(answer.addresses) == {addr_entry(ipv4), addr_entry(ipv6)}
    answer.serialize()


def test_the_same_address_reaches_a_peer_that_can_take_it() -> None:
    """An address addrv1 could not carry still reaches an addrv2 peer."""
    onion = an_address(network_id=BIP155Network.TORV3)
    node, conn, sent = make_node([onion], prefer_addressv2=True)
    getaddr(node, b"", conn)
    (answer,) = sent
    assert answer.addresses == (onion,)


def test_nothing_known_is_answered_with_nothing() -> None:
    """A `getaddr` against an empty table gets no answer at all."""
    node, conn, sent = make_node([])
    getaddr(node, b"", conn)
    assert not sent


def test_a_getaddr_from_an_outbound_peer_is_ignored() -> None:
    """ISS 1177: Core answers a `getaddr` only on an inbound connection.

    Ignored before the once-per-connection flag is set, as Core returns
    ahead of `m_getaddr_recvd`.
    """
    node, conn, sent = make_node([an_address()], inbound=False)
    getaddr(node, b"", conn)
    assert not sent
    assert conn.answered_getaddr is False
    assert conn.addr_relay_enabled is False


def test_nothing_known_is_answered_with_nothing_over_addrv2_either() -> None:
    """The same silence holds for an addrv2 peer, not only an addrv1 one."""
    node, conn, sent = make_node([], prefer_addressv2=True)
    getaddr(node, b"", conn)
    assert not sent


def test_a_getaddr_answer_is_a_sample_not_the_whole_table() -> None:
    """A `getaddr` answer is a 23% sample of the known table, not all of it.

    #71: Core's own reason for not serving the live table is that doing
    so tells anyone who asks the complete set of peers this node knows
    of. 500 addresses, 23% rounded up is 115 -- under MAX_ADDR_TO_SEND,
    so this also proves one sample answers in one message rather than
    several.
    """
    addresses = [an_address(n) for n in range(500)]
    node, conn, sent = make_node(addresses)
    getaddr(node, b"", conn)
    # Core's `SetupAddressRelay`, for an inbound peer's `getaddr`
    assert conn.addr_relay_enabled is True
    (answer,) = sent
    assert len(answer.addresses) == 115
    # a sample of what is known, not addresses invented for the answer
    assert set(answer.addresses) <= {addr_entry(address) for address in addresses}
    # drawn without replacement
    assert len(set(answer.addresses)) == len(answer.addresses)


def test_a_getaddr_answer_is_capped_at_max_addr_to_send() -> None:
    """A large table is answered up to `MAX_ADDR_TO_SEND`, not 23% of it.

    #71: the chunking Core itself misbehaves a peer over is right at
    1000 -- 23% of 10000 is 2300, so the cap and not the percentage is
    what bounds this answer.
    """
    addresses = [an_address(n) for n in range(10000)]
    node, conn, sent = make_node(addresses, prefer_addressv2=True)
    getaddr(node, b"", conn)
    (answer,) = sent
    assert len(answer.addresses) == MAX_ADDR_TO_SEND


def test_a_getaddr_answer_replaces_what_was_queued_and_waits_for_the_send() -> None:
    """ISS 1867: Core's `GETADDR` handler clears the queue, then queues."""
    address = an_address()
    node, conn, sent = make_node([address])
    queued = an_address(5)
    conn.push_address(queued)
    answer_getaddr(node, b"", conn)
    assert sent == []
    assert conn.take_addresses() == [address]


def test_a_getaddr_answer_goes_through_one_replacement_of_the_queue() -> None:
    """ISS 1867: a send never finds half the answer, so it is one call."""
    address = an_address()
    node, conn, _ = make_node([address])
    calls: list[list[NetworkAddressV2]] = []
    replace = conn.replace_addresses

    def recording(addresses: Sequence[NetworkAddressV2]) -> None:
        calls.append(list(addresses))
        replace(addresses)

    conn.replace_addresses = recording
    answer_getaddr(node, b"", conn)
    assert calls == [[address]]


def test_a_second_getaddr_on_the_same_connection_is_ignored() -> None:
    """A peer asking `getaddr` twice on one connection is served the table once.

    #71: a peer asking in a loop is served the table once.
    """
    address = an_address()
    node, conn, sent = make_node([address])
    getaddr(node, b"", conn)
    getaddr(node, b"", conn)
    assert len(sent) == 1


def another_conn(
    sent: list[Any], *, addr_cache_key: tuple[int, str, int] = _A_CACHE_KEY
) -> Any:
    """Build a second peer stand-in sharing `sent` with `make_node`'s own.

    `addr_cache_key` defaults to the same key `make_node` does, so the
    two share one `getaddr` cache unless a test asks otherwise.
    """
    return with_address_queue(
        SimpleNamespace(
            prefer_addressv2=False,
            send=sent.append,
            answered_getaddr=False,
            permissions=NetPermissionFlags.NONE,
            inbound=True,
            addr_cache_key=addr_cache_key,
            addr_known=AddrKnown(),
        )
    )


def test_two_connections_close_together_are_answered_the_same_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two peers asking `getaddr` close together get the identical sample.

    #71: a fresh `secrets.SystemRandom().sample` per connection would
    let two peers connecting close together compare answers and infer
    what changed between them, which answering once per connection
    alone does not stop -- a new connection still draws fresh.
    """
    draws: list[list[NetworkAddressV2]] = []

    def counting_sample(
        self: PeerDB, max_addresses: int, max_pct: int
    ) -> list[NetworkAddressV2]:
        active = an_unsampled_table(self, max_addresses, max_pct)
        draws.append(active)
        return active

    monkeypatch.setattr(PeerDB, "get_addr", counting_sample)
    address = an_address()
    node, conn1, sent = make_node([address])
    conn2 = another_conn(sent)
    getaddr(node, b"", conn1)
    getaddr(node, b"", conn2)
    assert len(draws) == 1
    assert sent[0].addresses == sent[1].addresses


def test_two_connections_on_different_local_sockets_are_answered_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1478: two different `addr_cache_key`s draw two separate samples.

    Core's own reason, quoted in `getaddr`'s docstring: a node reachable
    at two local sockets must not let a peer on one compare its answer
    against a peer on the other to link the two as one node. Patched to
    return a distinct one-element list per call -- a `random.sample`
    stand-in that a shared cache would make answer the *first* call's
    value twice over, which this distinguishes from two real, separate
    draws.
    """
    calls = 0

    def distinct_sample(
        self: PeerDB, max_addresses: int, max_pct: int
    ) -> list[NetworkAddressV2]:
        nonlocal calls
        calls += 1
        (only,) = self.addresses
        return [replace(only, port=only.port + calls)]

    monkeypatch.setattr(PeerDB, "get_addr", distinct_sample)
    address = an_address()
    node, conn1, sent = make_node([address])
    conn2 = another_conn(sent, addr_cache_key=a_different_cache_key())
    getaddr(node, b"", conn1)
    getaddr(node, b"", conn2)
    assert calls == 2
    assert sent[0].addresses != sent[1].addresses
    peer_db = node.p2p_manager.peer_db
    assert len(peer_db.addr_response_caches) == 2


def test_the_cached_sample_is_redrawn_once_it_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past `_ADDR_SAMPLE_LIFETIME` plus jitter, a new `getaddr` draws fresh."""
    draws: list[list[NetworkAddressV2]] = []

    def counting_sample(
        self: PeerDB, max_addresses: int, max_pct: int
    ) -> list[NetworkAddressV2]:
        active = an_unsampled_table(self, max_addresses, max_pct)
        draws.append(active)
        return active

    monkeypatch.setattr(PeerDB, "get_addr", counting_sample)
    address = an_address()
    node, conn1, sent = make_node([address])
    conn2 = another_conn(sent)
    base_time = time.time()
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: base_time)
        getaddr(node, b"", conn1)
    with monkeypatch.context() as patch:
        # past the lifetime and the jitter both, so this is past the
        # expiration however the jitter draw landed
        future = base_time + cb._ADDR_SAMPLE_LIFETIME + cb._ADDR_SAMPLE_JITTER + 1
        patch.setattr(time, "time", lambda: future)
        getaddr(node, b"", conn2)
    assert len(draws) == 2


def test_a_discouraged_host_is_left_out_of_a_getaddr_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1089: Core's `GetAddressesUnsafe` leaves a discouraged host out.

    Whatever port it was recorded on, and after the draw: the sample
    patched to the identity here, what is left out is only the host.
    """
    monkeypatch.setattr(PeerDB, "get_addr", an_unsampled_table)
    now = int(time.time())
    kept = peer_address("1.2.3.4", 18444, timestamp=now)
    discouraged = peer_address("1.2.3.5", 18444, timestamp=now)
    node, conn, sent = make_node(
        [kept, discouraged],
        prefer_addressv2=True,
        discouraged=[replace(discouraged, port=50000)],
    )
    getaddr(node, b"", conn)
    (answer,) = sent
    assert answer.addresses == (kept,)


def test_what_the_peer_knows_is_left_out_of_a_getaddr_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1851: Core's `PushAddress` and `MaybeSendAddr` read `m_addr_known`.

    An address the filter holds is left out, and so is one it finds
    without having held it; what is sent is recorded in it.
    """
    monkeypatch.setattr(PeerDB, "get_addr", an_unsampled_table)
    now = int(time.time())
    held = peer_address("1.2.3.4", 18444, timestamp=now)
    bloom = a_small_filter(service_key(held))
    hosts = (f"10.0.{i // 256}.{i % 256}" for i in range(2000))
    candidates = (peer_address(host, 18444, timestamp=now) for host in hosts)
    never = next(a for a in candidates if service_key(a) in bloom)
    sent_one = peer_address("1.2.3.5", 18444, timestamp=now)
    node, conn, sent = make_node([held, never, sent_one], prefer_addressv2=True)
    conn.addr_known = bloom
    getaddr(node, b"", conn)
    (answer,) = sent
    assert answer.addresses == (sent_one,)
    assert service_key(sent_one) in conn.addr_known


def test_an_address_a_peer_gossips_is_known_to_it_discouraged_or_not() -> None:
    """ISS 1851: Core's `AddAddressKnown` runs before the discouraged check."""
    kept = a_gossiped_address("1.2.3.4")
    discouraged = a_gossiped_address("1.2.3.5")
    node = a_handshake_node(
        peer_db=PeerDB(cast("Chain", None), cast("Path", None)),
        discouraged_hosts=["1.2.3.5"],
    )
    peer = a_gossiping_peer()
    addrv2(node, AddrV2([kept, discouraged]).serialize(), peer)
    assert service_key(kept) in peer.addr_known
    assert service_key(discouraged) in peer.addr_known


def test_the_record_of_known_addresses_is_sized_as_core_s() -> None:
    """ISS 1851: Core's `{5000, 0.001}` filter.

    The figures are what Core's own filter printed for those parameters, in
    `tests/unit/_data/core_rolling_bloom_runs.txt`.
    """
    bloom = AddrKnown()
    assert (bloom._lane_bytes // 8, bloom._per_generation, bloom._size) == (
        10,
        2_500,
        3_370,
    )


def test_a_banned_host_is_left_out_of_a_getaddr_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core's `GetAddressesUnsafe` leaves a banned host out, by subnet."""
    monkeypatch.setattr(PeerDB, "get_addr", an_unsampled_table)
    now = int(time.time())
    kept = peer_address("1.2.3.4", 18444, timestamp=now)
    banned = peer_address("5.6.7.8", 18444, timestamp=now)
    node, conn, sent = make_node(
        [kept, banned], prefer_addressv2=True, banned=["5.6.0.0/16"]
    )
    getaddr(node, b"", conn)
    (answer,) = sent
    assert answer.addresses == (kept,)


def a_version(
    *,
    protocol: int = PROTOCOL_VERSION,
    services: ServiceFlags = ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_WITNESS,
    nonce: int = 7,
    relay: bool | None = True,
    addr_from_port: int = 18444,
    addr_recv: str = "0.0.0.0",  # noqa: S104
) -> bytes:
    """Build a serialized `version`, as the `version` callback receives one."""
    return a_parsed_version(
        addr_recv=addr_recv,
        protocol=protocol,
        services=services,
        nonce=nonce,
        relay=relay,
        addr_from_port=addr_from_port,
    ).serialize()


def a_parsed_version(
    *,
    protocol: int = PROTOCOL_VERSION,
    services: ServiceFlags = ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_WITNESS,
    nonce: int = 7,
    relay: bool | None = True,
    addr_from_port: int = 18444,
    addr_recv: str = "0.0.0.0",  # noqa: S104
) -> Version:
    """Return the parsed `Version` `a_version` serializes, for field reads."""
    return Version(
        version=protocol,
        services=services,
        timestamp=1,
        addr_recv=NetworkAddress(0, addr_recv, 18444),
        addr_from=NetworkAddress(services, "5.6.7.8", addr_from_port),
        nonce=nonce,
        user_agent=b"/Btclib/",
        start_height=0,
        relay=relay,
    )


def a_peer(**attributes: Any) -> Any:
    """Build a `Connection` double at every field a callback may read or write.

    `**attributes` overrides any default, for the one or two fields a given test
    needs to start from something other than the ordinary just-connected shape.
    """
    sent: list[Any] = []
    stopped = []
    peer = SimpleNamespace(
        id=0,
        send=sent.append,
        sent=sent,
        stop=lambda: stopped.append(True),
        stopped=stopped,
        # recorded among what was sent, so that its place after them shows
        stop_when_sent=lambda: sent.append("stop_when_sent"),
        status=P2pConnStatus.Open,
        # Core's `fPauseSend`, as a fresh connection starts: never set
        # here, as a real connection whose peer reads promptly never
        # sets it
        pause_send=False,
        version_message=None,
        block_availability=BlockAvailability(),
        chain_sync=ChainSyncTimeoutState(),
        wtxidrelay_received=False,
        prefer_addressv2=False,
        prefers_headers=False,
        requested_hb_cmpctblocks=False,
        provides_cmpctblocks=False,
        bip152_highbandwidth_to=False,
        # what Connection sets, and what the version callback overwrites
        relay_tx=True,
        # what `Connection` starts at; `Mempool.get_tx_for_relay` says what
        # it serves
        last_inv_sequence=1,
        download_queue=[],
        ping_sent=0,
        continuation_block=None,
        ping_nonce=0,
        latency=0,
        # what `handle_p2p` sets before each callback, from the queue
        time_received=0,
        # what `Connection` starts every fresh connection at, and what
        # `version`, `pong`, `block` and `tx` write for eviction (ISS 1064)
        min_ping_time=math.inf,
        last_novel_block_time=0,
        last_novel_tx_time=0,
        # and what `headers` writes, for the extra full-relay peer's
        # eviction (ISS 1100)
        last_block_announcement=0,
        # what `Connection` starts every connection at, and what `headers`
        # sets while a low-work headers sync runs (ISS 1246)
        headers_sync=None,
        has_all_wanted_services=False,
        _ping_lock=threading.Lock(),
        send_ping=lambda: sent.append("ping"),
        own_version=lambda: "version",
        client=SimpleNamespace(getpeername=lambda: ("1.2.3.4", 18444)),
        inbound=False,
        # what `Connection` starts every connection at, and what
        # `P2pManager.create_connection` sets for a peer it drew itself
        automatic=False,
        # what `Connection` starts every connection at, and what
        # `P2pManager.create_connection` sets for a block-relay-only one,
        # a feeler or an addr-fetch connection
        block_relay=False,
        feeler=False,
        addr_fetch=False,
        permissions=NetPermissionFlags.NONE,
        address=peer_address("1.2.3.4", 18444),
        stats=PeerStats(),
        known_tx_inventory=KnownTxInventory(),
        addr_known=AddrKnown(),
        # what `Connection` starts every connection at, and what
        # `verack`, `addr` and `addrv2` spend and top up (ISS 1166)
        addr_token_bucket=1.0,
        addr_token_timestamp=time.time(),
        # what `Connection` starts every connection at (ISS 1178)
        addr_relay_enabled=False,
        getaddr_sent=False,
    )
    peer.__dict__.update(attributes)
    return peer


def a_gossiping_peer(**attributes: Any) -> Any:
    """Build a peer this node dialled, whose address tokens `version` topped up.

    `**attributes` overrides any default, as for `a_peer`.
    """
    return a_peer(**{"addr_token_bucket": 1.0 + MAX_ADDR_TO_SEND, **attributes})


def a_gossiped_address(
    host: str, services: int = ServiceFlags.NODE_NETWORK
) -> NetworkAddressV2:
    """Build what a peer gossips of `host`: by default a full node, seen now."""
    return peer_address(host, 18444, timestamp=int(time.time()), services=services)


def _as_stored(
    address: NetworkAddressV2, *, source: NetworkAddressV2 | None = None
) -> NetworkAddressV2:
    """Return `address` as `add_addresses` stores it, gossiped by `source`.

    Mirrors `add_addresses`'s own penalty (`address.py`): none where
    `address` and `source` share a host -- a self-announcement, port
    aside, `address_module._host` rather than `endpoint_key` since an
    inbound `source`'s own port is an ephemeral one
    (btclib-org/btclib-node#1380) --
    `address_module._GOSSIP_TIME_PENALTY` otherwise. `source` defaults
    to `a_peer()`'s own default address, which is what every test below
    gossips through unless it builds its own peer at another one.
    """
    if source is None:
        source = a_peer().address
    penalty = (
        0
        if address_module._host(address) == address_module._host(source)
        else address_module._GOSSIP_TIME_PENALTY
    )
    return replace(address, timestamp=max(0, int(address.timestamp - penalty)))


def a_handshake_node(
    *,
    pending_outbound_nonces: Sequence[int] = (),
    status: NodeStatus = NodeStatus.HeaderSynced,
    peer_db: Any = None,
    promote_connection: Any = None,
    min_relay_feerate: FeeRate = DEFAULT_MIN_RELAY_FEERATE,
    discouraged_hosts: Sequence[str] = (),
    banned: Sequence[str] = (),
    evicts: bool = True,
    best_block_time: int = 0,
) -> Any:
    """Build a node double with just what handshake callbacks read or write.

    `is_discouraged` answers for the IPs `discouraged_hosts` names,
    whatever the port, the ban list holds the subnets of `banned`, and
    the peer table is an empty one in memory unless `peer_db` names
    another. `config.block_notify`/`config.alert_notify` are `""` and
    `warnings` an empty `notify.Warnings` -- `check_fork_warning_conditions`
    reaches both wherever a callback built on this double invalidates a
    block (btclib-org/btclib-node#1522). `evict_tx_peer_if_full` answers
    `evicts`, recording each `protect_peer` in `eviction_asks`.
    """
    discouraged, record = discourage_recorder()
    eviction_asks: list[int | None] = []

    def evict_tx_peer_if_full(protect_peer: int | None = None) -> bool:
        eviction_asks.append(protect_peer)
        return evicts

    seen: list[Any] = []
    relayed: list[Any] = []
    discouraged_keys = {host_key(peer_address(host, 0)) for host in discouraged_hosts}
    own_nonces = set(pending_outbound_nonces)
    return SimpleNamespace(
        status=status,
        # `Node.best_block_time`, the active tip's block time
        best_block_time=best_block_time,
        # what a `Connection` frames with, `V1Transport` taking its magic
        chain=RegTest(),
        config=SimpleNamespace(
            min_relay_feerate=min_relay_feerate,
            pruned=False,
            minimum_chain_work=0,
            block_notify="",
            alert_notify="",
            tx_send_rate=DEFAULT_TX_SEND_RATE,
        ),
        warnings=Warnings(),
        # `Node.outbound_time_offsets`, which `version` appends to
        outbound_time_offsets=deque(maxlen=50),
        p2p_manager=SimpleNamespace(
            connections={},
            pending_outbound_nonces=own_nonces,
            is_self_connect_nonce=own_nonces.__contains__,
            peer_db=(PeerDB(cast("Chain", None), None) if peer_db is None else peer_db),
            promote_connection=promote_connection or (lambda conn_id: None),
            maybe_discourage_and_disconnect=record,
            discouraged=discouraged,
            is_discouraged=lambda address: host_key(address) in discouraged_keys,
            ban_man=a_ban_man(*banned),
            seen_local=seen.append,
            relay_address=lambda conn, address, now: relayed.append((conn, address)),
            relayed=relayed,
            evict_tx_peer_if_full=evict_tx_peer_if_full,
            eviction_asks=eviction_asks,
        ),
        chainstate=SimpleNamespace(
            block_index=SimpleNamespace(
                get_block_locator_hashes=lambda: [b"\x00" * 32],
                # a one-block chain, tip height 0: `tx`'s own `add_tx`
                # call reads `len(active_chain) - 1` for `Mempool.add_tx`'s
                # own `height`, and no test here asserts on the value it
                # stores. btclib-org/btclib-node#1397
                active_chain=[b"\x00" * 32],
                # that one block, timed now and the best header: a
                # transaction accepted here is one the fee estimator tracks
                header_dict={
                    b"\x00" * 32: SimpleNamespace(
                        header=SimpleNamespace(time=datetime.now(UTC))
                    )
                },
                header_index=[b"\x00" * 32],
            )
        ),
        logger=SimpleNamespace(
            info=lambda *a: None,
            warning=lambda *a: None,
            log_debug=lambda *a: None,
            error=lambda *a: None,
        ),
        seen_local_hosts=seen,
    )


def commands(peer: Any) -> list[str]:
    """Return the command a message travels under, or itself if a string."""
    return [
        message if isinstance(message, str) else type(message).__name__
        for message in peer.sent
    ]


@pytest.mark.parametrize("evicts", [True, False])
def test_an_inbound_tx_relay_peer_asks_for_an_eviction_ahead_of_verack(
    *, evicts: bool
) -> None:
    """ISS 1769: Core's `MaybeDisconnectForTxRelayCapacity`, the peer protected.

    Where another peer can go, the handshake goes on; where none can,
    the peer is dropped ahead of `verack`, after the three messages
    Core also sends it first, with Core's own log line.
    """
    node = a_handshake_node(evicts=evicts)
    logged: list[str] = []
    node.logger.log_debug = lambda _category, msg, *args: logged.append(msg % args)
    peer = a_peer(id=7, inbound=True)
    version(node, a_version(relay=True), peer)
    assert node.p2p_manager.eviction_asks == [7]
    assert bool(peer.stopped) is not evicts
    dropped = (
        "failed to find a tx-relaying eviction candidate - connection dropped"
        " after version message, peer=7"
    )
    assert (dropped in logged) is not evicts
    if evicts:
        assert commands(peer)[:4] == ["version", "WtxidRelay", "SendAddrV2", "Verack"]
    else:
        assert commands(peer) == ["version", "WtxidRelay", "SendAddrV2"]


@pytest.mark.parametrize(
    ("inbound", "relay"), [(True, False), (False, True)], ids=["inbound", "outbound"]
)
def test_a_peer_that_takes_no_inbound_relay_slot_asks_for_no_eviction(
    *, inbound: bool, relay: bool
) -> None:
    """ISS 1769: a block-relay-only inbound peer, or one this node dialled.

    Neither is held to the relay share, so neither asks
    `evict_tx_peer_if_full`, and each is sent `verack`.
    """
    node = a_handshake_node(evicts=False)
    peer = a_peer(inbound=inbound)
    version(node, a_version(relay=relay), peer)
    assert node.p2p_manager.eviction_asks == []
    assert not peer.stopped
    assert "Verack" in commands(peer)


def test_a_version_is_answered_with_what_this_node_speaks() -> None:
    """A compatible `version` gets this node's own handshake trio in reply."""
    node = a_handshake_node()
    peer = a_peer()
    version(node, a_version(), peer)
    assert commands(peer) == ["WtxidRelay", "SendAddrV2", "Verack", "GetAddr"]
    assert isinstance(peer.sent[0], WtxidRelay)
    assert isinstance(peer.sent[1], SendAddrV2)
    assert isinstance(peer.sent[2], Verack)
    assert peer.relay_tx is True
    assert not peer.stopped
    assert not node.p2p_manager.discouraged


def test_a_version_records_the_peer_s_clock_against_this_node_s() -> None:
    """`time_offset` is the peer's timestamp less this node's clock, seconds.

    `a_version` carries a timestamp of 1, so the offset is minus the
    seconds since the epoch at the moment the callback read it.
    """
    peer = a_peer()
    before = int(time.time())
    version(a_handshake_node(), a_version(), peer)
    after = int(time.time())
    assert 1 - after <= peer.stats.time_offset <= 1 - before


@pytest.mark.parametrize(
    ("inbound", "feeler", "sampled"),
    [(False, False, True), (False, True, True), (True, False, False)],
    ids=["outbound", "feeler", "inbound"],
)
def test_a_version_samples_the_clock_of_a_peer_this_node_dialled(
    *, inbound: bool, feeler: bool, sampled: bool
) -> None:
    """ISS 2128: an outbound peer's `time_offset` joins `outbound_time_offsets`.

    Core adds the offset of every peer that is not inbound, a feeler
    included, to `m_outbound_time_offsets` (`src/net_processing.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag), whose median
    `getnetworkinfo` answers as `timeoffset`.
    """
    node = a_handshake_node()
    peer = a_peer(inbound=inbound, feeler=feeler)
    version(node, a_version(), peer)
    assert list(node.outbound_time_offsets) == (
        [peer.stats.time_offset] if sampled else []
    )


def test_a_version_checks_the_clock_warning_of_a_peer_this_node_dialled() -> None:
    """ISS 2282: Core's `WarnIfOutOfSync` runs after each outbound sample.

    `a_version`'s timestamp of 1 is decades behind this node's clock, so
    the fifth peer dialled sets the warning and logs it
    (`src/net_processing.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag).
    """
    node = a_handshake_node()
    logged: list[str] = []
    node.logger.warning = logged.append
    for _ in range(4):
        version(node, a_version(), a_peer())
    assert not node.warnings.get_messages()
    assert not logged
    version(node, a_version(), a_peer())
    assert len(node.warnings.get_messages()) == 1
    assert logged == node.warnings.get_messages()


def test_an_inbound_version_leaves_the_clock_warning_unchecked() -> None:
    """ISS 2282: Core checks the warning only where it adds a sample.

    The samples here are out of sync and the warning not yet set, so an
    inbound peer's `version` that checked it would set it and log it.
    """
    node = a_handshake_node()
    node.outbound_time_offsets.extend([3600] * 5)
    logged: list[str] = []
    node.logger.warning = logged.append
    version(node, a_version(), a_peer(inbound=True))
    assert not node.warnings.get_messages()
    assert not logged


def test_a_second_version_ahead_of_verack_is_ignored_outright() -> None:
    """A repeat `version`, `version_message` already set, gets no reply at all.

    Core's own guard against `pfrom.nVersion != 0`: no `WtxidRelay`,
    `SendAddrV2` or `Verack` resent, no discouragement, no drop --
    matching a peer's second `verack` and `wtxidrelay`, each already
    idempotent for the same reason. btclib-org/btclib-node#482
    """
    node = a_handshake_node()
    peer = a_peer(version_message=a_parsed_version())
    version(node, a_version(), peer)
    assert not peer.sent
    assert not peer.stopped
    assert not node.p2p_manager.discouraged


def test_a_version_carrying_our_own_nonce_is_this_node_calling_itself() -> None:
    """A `version` carrying this node's own nonce is a self-connection, dropped.

    ISS 1090: dropped and not discouraged, as Core's "connected to self"
    is `fDisconnect` alone.
    """
    node = a_handshake_node(pending_outbound_nonces=[7])
    peer = a_peer()
    version(node, a_version(nonce=7), peer)
    assert peer.stopped == [True]
    assert not peer.sent
    assert not node.p2p_manager.discouraged


@pytest.mark.parametrize("inbound", [False, True], ids=["outbound", "inbound"])
@pytest.mark.parametrize(
    ("refused", "services"),
    [
        (
            a_version(nonce=7, services=ServiceFlags.NODE_WITNESS),
            ServiceFlags.NODE_WITNESS,
        ),
        (
            a_version(
                protocol=MIN_PEER_PROTO_VERSION - 1, services=ServiceFlags.NODE_NETWORK
            ),
            ServiceFlags.NODE_NETWORK,
        ),
        (a_version(services=ServiceFlags.NODE_NETWORK), ServiceFlags.NODE_NETWORK),
    ],
    ids=["self-connect", "obsolete", "no witness"],
)
def test_an_outbound_peer_s_own_services_replace_its_row_s(
    refused: bytes, services: ServiceFlags, *, inbound: bool
) -> None:
    """ISS 1276, ISS 1326: Core's `SetServices` of an outbound `version`.

    Ahead of every refusal, so the row is written whether the peer is
    dropped as a self-connection, as obsolete or for missing
    `NODE_WITNESS`; an inbound peer's word is not taken.
    """
    peer = a_peer(inbound=inbound, automatic=True)
    full = ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_WITNESS
    peer_db = PeerDB(cast("Chain", None), None)
    peer_db.add_addresses([replace(peer.address, services=full)])
    node = a_handshake_node(pending_outbound_nonces=[7], peer_db=peer_db)
    version(node, refused, peer)
    (row,) = peer_db.addresses
    assert row.services == (full if inbound else services)
    if not inbound:
        assert peer.stopped == [True]


@pytest.mark.parametrize("inbound", [True, False], ids=["inbound", "outbound"])
def test_an_inbound_peer_is_answered_with_this_node_s_version(*, inbound: bool) -> None:
    """ISS 1207: Core's `PushNodeVersion`, ahead of the rest, inbound only.

    An outbound connection sent its own `version` on opening.
    """
    node = a_handshake_node()
    peer = a_peer(inbound=inbound)
    version(node, a_version(), peer)
    expected = ["WtxidRelay", "SendAddrV2", "Verack"]
    if inbound:
        assert commands(peer) == ["version", *expected]
    else:
        # the `getaddr` of ISS 1178
        assert commands(peer) == [*expected, "GetAddr"]


@pytest.mark.parametrize(
    ("inbound", "address", "seen"),
    [
        (True, "8.8.8.8", ["8.8.8.8"]),
        (True, "192.168.1.2", []),
        (True, "0.0.0.0", []),  # noqa: S104
        (False, "8.8.8.8", []),
    ],
    ids=["routable", "private", "unspecified", "outbound"],
)
def test_a_version_raises_the_score_of_the_address_an_inbound_peer_saw(
    *, inbound: bool, address: str, seen: list[str]
) -> None:
    """ISS 1646: Core's `SeenLocal`, of a routable `addrMe`, inbound only."""
    node = a_handshake_node()
    version(node, a_version(addr_recv=address), a_peer(inbound=inbound))
    assert [str(host) for host in node.seen_local_hosts] == seen


def test_a_version_refused_does_not_raise_a_score() -> None:
    """ISS 1646: `SeenLocal` follows every refusal of the `version` handler."""
    node = a_handshake_node()
    peer = a_peer(inbound=True)
    version(
        node,
        a_version(protocol=MIN_PEER_PROTO_VERSION - 1, addr_recv="8.8.8.8"),
        peer,
    )
    assert node.seen_local_hosts == []


@pytest.mark.parametrize(
    ("protocol", "nonce"),
    [(MIN_PEER_PROTO_VERSION - 1, 8), (PROTOCOL_VERSION, 7)],
    ids=["obsolete", "self-connect"],
)
def test_an_inbound_peer_refused_is_sent_no_version(
    *, protocol: int, nonce: int
) -> None:
    """ISS 1207: a refused inbound peer learns nothing of this node."""
    node = a_handshake_node(pending_outbound_nonces=[7])
    peer = a_peer(inbound=True)
    version(node, a_version(protocol=protocol, nonce=nonce), peer)
    assert peer.stopped == [True]
    assert not peer.sent


def test_a_peer_speaking_an_older_protocol_is_let_go() -> None:
    """A `version` below `MIN_PEER_PROTO_VERSION` is refused, not discouraged.

    ISS 1090: Core's obsolete-version refusal is `fDisconnect` alone.
    """
    node = a_handshake_node()
    peer = a_peer()
    version(node, a_version(protocol=MIN_PEER_PROTO_VERSION - 1), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged


@pytest.mark.parametrize(
    ("protocol", "sent"),
    [
        (MIN_PEER_PROTO_VERSION, ["Verack", "GetAddr", "FinalAlert"]),
        (70012, ["Verack", "GetAddr", "FinalAlert"]),
        (70013, ["Verack", "GetAddr"]),
        (WTXID_RELAY_VERSION - 1, ["Verack", "GetAddr"]),
    ],
)
def test_a_peer_at_or_above_the_floor_is_kept_without_wtxid_relay(
    protocol: int, sent: list[str]
) -> None:
    """ISS 1180: kept from `MIN_PEER_PROTO_VERSION`, as Core keeps it.

    Below `WTXID_RELAY_VERSION` it is sent neither `wtxidrelay` nor
    `sendaddrv2`, which Core too sends only from 70016 up. At 70012 or
    below it is sent Core's final `alert` last (ISS 1205).
    """
    node = a_handshake_node()
    peer = a_peer()
    version(node, a_version(protocol=protocol), peer)
    assert not peer.stopped
    assert commands(peer) == sent


def test_a_peer_drawn_without_the_witness_service_is_let_go() -> None:
    """A drawn peer without `NODE_WITNESS` is refused, not discouraged.

    ISS 1138: before this node wants blocks too, `NODE_WITNESS` being in
    every set Core's `GetDesirableServiceFlags` answers.
    """
    node = a_handshake_node()
    assert node.status < NodeStatus.BlockSynced
    peer = a_peer(automatic=True)
    version(node, a_version(services=ServiceFlags.NODE_NETWORK), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged  # ISS 1090


def test_an_addr_fetch_peer_without_the_witness_service_is_let_go() -> None:
    """An addr-fetch peer is `_expects_services` too, `automatic` or not.

    `ExpectServicesFromConn` (`src/net.h:851-861`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag) is `true` for `ADDR_FETCH`,
    and `P2pManager.create_connection` gives such a peer `automatic=False`
    (btclib-org/btclib-node#1284) -- so this refusal would miss it
    entirely without `_expects_services` covering `conn.addr_fetch` too.
    """
    node = a_handshake_node()
    assert node.status < NodeStatus.BlockSynced
    peer = a_peer(addr_fetch=True)
    version(node, a_version(services=ServiceFlags.NODE_NETWORK), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged  # ISS 1090


def test_an_addr_fetch_peer_with_neither_service_is_dropped() -> None:
    """An addr-fetch peer missing every wanted service is refused too.

    The `has_all_desirable_services` half of the same gap: `_refuses`'s
    services check reaches an addr-fetch connection whichever service it
    lacks.
    """
    pruned = ServiceFlags.NODE_WITNESS
    node = a_handshake_node(status=NodeStatus.BlockSynced)
    peer = a_peer(addr_fetch=True)
    version(node, a_version(services=pruned), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged


@pytest.mark.parametrize("inbound", [True, False], ids=["inbound", "manual"])
def test_a_peer_not_drawn_is_kept_without_the_witness_service(*, inbound: bool) -> None:
    """ISS 1138: Core's `ExpectServicesFromConn` is false for either kind.

    A manual peer is outbound and not block-relay-only, so `version`
    sends it a `getaddr` (ISS 1178) whichever service it lacks; an
    inbound one gets none.
    """
    node = a_handshake_node()
    peer = a_peer(inbound=inbound)
    version(node, a_version(services=ServiceFlags.NODE_NETWORK), peer)
    assert not peer.stopped
    assert commands(peer)[-1] == ("Verack" if inbound else "GetAddr")
    assert not peer.has_all_wanted_services


# a mock time, so that a tip's age in seconds is exact
_NOW = 1_700_000_000
# `NODE_NETWORK_LIMITED_ALLOW_CONN_BLOCKS` target spacings, in seconds:
# a tip this old is past the limited peer's allowance
_ALLOWANCE = (
    cb._NODE_NETWORK_LIMITED_ALLOW_CONN_BLOCKS * RegTest().consensus.pow_target_spacing
)
_LIMITED = ServiceFlags.NODE_NETWORK_LIMITED | ServiceFlags.NODE_WITNESS


def a_node_with_a_tip_aged(age: int, status: NodeStatus) -> Any:
    """Build `a_handshake_node` at `_NOW`, its tip `age` seconds old."""
    clock.set_mock_time(_NOW)
    return a_handshake_node(status=status, best_block_time=_NOW - age)


@pytest.mark.parametrize(
    "status", [NodeStatus.HeaderSynced, NodeStatus.BlockSynced], ids=lambda s: s.name
)
@pytest.mark.parametrize(
    "services",
    [ServiceFlags.NODE_NONE, ServiceFlags.NODE_NETWORK, ServiceFlags.NODE_WITNESS],
    ids=lambda s: s.name,
)
@pytest.mark.parametrize(
    "kind",
    [
        {"automatic": True},
        {"automatic": True, "block_relay": True},
        {"addr_fetch": True},
    ],
    ids=["outbound-full-relay", "block-relay-only", "addr-fetch"],
)
def test_a_typed_peer_short_of_the_desirable_services_is_let_go(
    kind: dict[str, bool], services: ServiceFlags, status: NodeStatus
) -> None:
    """Core drops it where `ExpectServicesFromConn` holds, whatever the sync.

    ISS 2169: `src/net_processing.cpp`, at bitcoin/bitcoin@f0de87f040, the
    v32.1 tag. Not discouraged (ISS 1090).
    """
    node = a_node_with_a_tip_aged(0, status)
    peer = a_peer(inbound=False, **kind)
    version(node, a_version(services=services), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged


@pytest.mark.parametrize(
    ("age", "kept"),
    [
        # a tip time ahead of the clock
        (-1, True),
        (0, True),
        # the last second of depth 143
        (_ALLOWANCE - 1, True),
        # depth 144, the constant itself
        (_ALLOWANCE, False),
    ],
)
@pytest.mark.parametrize(
    "status", [NodeStatus.HeaderSynced, NodeStatus.BlockSynced], ids=lambda s: s.name
)
def test_a_limited_peer_has_the_desirable_services_only_near_the_tip(
    status: NodeStatus,
    age: int,
    kept: bool,  # noqa: FBT001
) -> None:
    """ISS 2169: Core's `GetDesirableServiceFlags`, by the tip's age alone.

    A `NODE_NETWORK_LIMITED | NODE_WITNESS` peer this node dialled is kept
    while `ApproximateBestBlockDepth` is under
    `NODE_NETWORK_LIMITED_ALLOW_CONN_BLOCKS`, and dropped from that depth
    on, whatever this node's sync state.
    """
    node = a_node_with_a_tip_aged(age, status)
    peer = a_peer(inbound=False, automatic=True)
    version(node, a_version(services=_LIMITED), peer)
    assert bool(peer.stopped) is not kept
    assert peer.has_all_wanted_services is kept


@pytest.mark.parametrize(
    "kind",
    [
        {"inbound": True},
        {"inbound": False, "automatic": False},
        {"inbound": False, "automatic": True, "feeler": True},
    ],
    ids=["inbound", "manual", "feeler"],
)
def test_a_peer_not_expected_to_offer_services_is_kept_with_none(
    kind: dict[str, bool],
) -> None:
    """ISS 2169: `ExpectServicesFromConn` is false for these three kinds.

    `NODE_NONE`, before this node is `BlockSynced` and with its tip
    fresh, where the typed kinds above are dropped.
    """
    node = a_node_with_a_tip_aged(0, NodeStatus.HeaderSynced)
    peer = a_peer(**kind)
    version(node, a_version(services=ServiceFlags.NODE_NONE), peer)
    assert not peer.stopped
    assert not peer.has_all_wanted_services


@pytest.mark.parametrize(
    ("services", "age", "wanted"),
    [
        (ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_WITNESS, _ALLOWANCE, True),
        (ServiceFlags.NODE_WITNESS, 0, False),
        (_LIMITED, 0, True),
        (_LIMITED, _ALLOWANCE, False),
    ],
)
def test_an_inbound_peer_records_whether_it_has_every_wanted_service(
    services: ServiceFlags,
    age: int,
    wanted: bool,  # noqa: FBT001
) -> None:
    """ISS 1064: Core's `m_has_all_wanted_services`, read by eviction.

    Recorded for an inbound peer too, which is never dropped for it: a
    limited peer counts while the tip is recent, as in the check above.
    """
    node = a_node_with_a_tip_aged(age, NodeStatus.BlockSynced)
    peer = a_peer(inbound=True)
    version(node, a_version(services=services), peer)
    assert peer.has_all_wanted_services is wanted
    assert not peer.stopped


def test_an_inbound_peer_with_neither_service_is_kept() -> None:
    """An inbound peer is never disconnected for its services, Core's own scope.

    `ExpectServicesFromConn` (net.h:851-860, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag) is `false` for an inbound
    connection -- this node accepted it, and never asked it for any
    particular service, so a missing one is not grounds to drop it,
    however synced this node is.
    """
    pruned = ServiceFlags.NODE_WITNESS
    node = a_handshake_node(status=NodeStatus.BlockSynced)
    peer = a_peer(inbound=True)
    version(node, a_version(services=pruned), peer)
    assert not peer.stopped
    assert not node.p2p_manager.discouraged


def test_a_dialled_peer_with_neither_service_is_dropped() -> None:
    """A peer this node drew and dialled, offering neither service, is refused.

    The third of three cases, beside the two above (#725), and not
    discouraged (ISS 1090).
    """
    pruned = ServiceFlags.NODE_WITNESS
    node = a_handshake_node(status=NodeStatus.BlockSynced)
    peer = a_peer(inbound=False, automatic=True)
    version(node, a_version(services=pruned), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged


def test_a_manual_peer_with_neither_service_is_kept() -> None:
    """A `-connect` or `-addnode` peer is not refused for the wanted services.

    Core's `ExpectServicesFromConn` is `false` for a `MANUAL` connection,
    which `automatic=False` on an outbound peer is here. `version` keeps
    such a peer whatever its services.
    """
    pruned = ServiceFlags.NODE_WITNESS
    node = a_handshake_node(status=NodeStatus.BlockSynced)
    peer = a_peer(inbound=False, automatic=False)
    version(node, a_version(services=pruned), peer)
    assert not peer.stopped
    assert commands(peer) == ["WtxidRelay", "SendAddrV2", "Verack", "GetAddr"]


def test_a_version_that_says_it_relays_nothing_is_taken_at_its_word() -> None:
    """A `version` with `relay=False` sets `relay_tx` false, right attribute.

    The flag goes to the attribute `Connection` defines, and nowhere
    else: `relay_txs`, one letter off `relay_tx`, is the near miss this
    catches.
    """
    peer = a_peer()
    version(a_handshake_node(), a_version(relay=False), peer)
    assert peer.relay_tx is False
    # `relay_txs`, one letter off, is not set: the flag goes only to the
    # attribute Connection defines
    assert not hasattr(peer, "relay_txs")


def test_a_version_without_the_relay_flag_is_a_peer_asking_for_relay() -> None:
    """A `version` with no relay flag is read as BIP37's own default: true.

    BIP37's default is what a peer older than the flag relies on: read as a
    false, it would be recorded as asking for the opposite.
    """
    peer = a_peer(relay_tx=False)
    version(a_handshake_node(), a_version(relay=None), peer)
    assert peer.relay_tx is True


@pytest.mark.parametrize("relay", [True, False])
def test_a_version_with_octets_past_its_relay_flag_is_answered(*, relay: bool) -> None:
    """ISS 2097: Core's `VERSION` reads up to the relay flag, and no further."""
    peer = a_peer(relay_tx=not relay)
    version(a_handshake_node(), a_version(relay=relay) + b"\x02\x00", peer)
    assert commands(peer) == ["WtxidRelay", "SendAddrV2", "Verack", "GetAddr"]
    assert peer.relay_tx is relay
    assert peer.version_message == a_parsed_version(relay=relay)


def test_the_octet_past_a_version_s_start_height_is_its_relay_flag() -> None:
    """ISS 2097: with no flag, Core reads the first octet past as one."""
    peer = a_peer(relay_tx=True)
    version(a_handshake_node(), a_version(relay=None) + b"\x00\x02", peer)
    assert "Verack" in commands(peer)
    assert peer.relay_tx is False


def test_a_version_with_no_user_agent_length_is_refused() -> None:
    """ISS 2097: with no user agent length to read, nothing is cut off."""
    with pytest.raises(BTClibValueError):
        version(a_handshake_node(), a_version()[:80], a_peer())


def test_a_relay_octet_that_is_neither_0_nor_1_still_costs_the_peer() -> None:
    """A relay byte that is neither 0 nor 1 raises, unlike Core's own leniency.

    Issue #149's second half, closed on this: Core's own
    Unserialize<bool> (serialize.h) reads any nonzero octet as true,
    where Version.parse raises for anything but 0x00/0x01. Core's own
    encoder (Serialize<bool>, the same serialize.h) can never write
    anything but 0x00/0x01: a bool converts to 0 or 1, nothing else, so
    no peer running Core -- or this node's own Version.serialize -- ever
    reaches this path, only an adversarial or already-broken one does.
    Refusing it is the policy kept.
    """
    peer = a_peer()
    # relay=None serializes nothing, so appending one raw octet is the
    # only relay byte this payload carries
    with pytest.raises(BTClibValueError):
        version(a_handshake_node(), a_version(relay=None) + b"\x02", peer)


def a_real_connection() -> Connection:
    """Build a real `Connection`, not a stand-in, for a defect a double misses.

    Not a stand-in: the defect this guards against is a callback writing
    an attribute no `Connection` has, which a `SimpleNamespace` peer
    takes without a word and a `Connection` takes just as quietly --
    Python attribute assignment does not check the name either way. What
    a real one adds is that the attribute asserted on below is the one
    the rest of the node reads.
    """
    manager = SimpleNamespace(node=a_handshake_node(), loop=None, peer_db=None)
    unroutable = peer_address("0.0.0.0", 18444)  # noqa: S104
    connection = Connection(
        cast("P2pManager", manager), socket.socket(), unroutable, 0, inbound=False
    )
    # Connection.send hands the message to an event loop this test does
    # not run; what it would send is tested above
    connection.send = lambda msg: None  # type: ignore[method-assign]
    return connection


@pytest.mark.parametrize(
    ("relay", "wanted"),
    [(True, True), (False, False), (None, True)],
    ids=["true", "false", "absent"],
)
def test_what_a_peer_said_about_relay_lands_on_the_connection(
    *, relay: bool | None, wanted: bool
) -> None:
    """`version`'s relay flag lands on `Connection.relay_tx` at every value."""
    connection = a_real_connection()
    with connection.client:
        assert connection.relay_tx is True  # BIP37's default until told
        version(a_handshake_node(), a_version(relay=relay), connection)
        assert connection.relay_tx is wanted


def test_a_verack_completes_the_handshake() -> None:
    """A valid `verack` promotes the peer and sends the post-handshake messages.

    `promote_connection`, moving the peer out of `pending_connections`
    and into `connections`, runs right where `P2pConnStatus.Connected`
    is set (btclib-org/btclib-node#131). No `GetHeaders` among them:
    whether this peer is asked for headers is
    `DownloadManager.sync_headers`'s to decide.
    """
    promoted: list[int] = []
    peer = a_peer(id=9, version_message=a_parsed_version(), wtxidrelay_received=True)
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(promote_connection=promoted.append, peer_db=peer_db)
    verack(node, b"", peer)
    assert peer.status == P2pConnStatus.Connected
    # no `sendheaders`: DownloadManager._send_due_sendheaders sends it,
    # and no `getaddr`: `version` sent it (ISS 1178)
    assert commands(peer) == ["SendCmpct", "ping"]
    # ISS 1206: Core's CMPCTBLOCKS_VERSION, low bandwidth
    assert peer.sent[0] == SendCmpct(announce=False, version=2)
    assert not peer.stopped
    # out of P2pManager.pending_connections and into connections, right
    # where P2pConnStatus.Connected is set: btclib-org/btclib-node#131
    assert promoted == [9]


def test_a_verack_stamps_ping_start_before_the_peer_is_promoted() -> None:
    """ISS 1768: `_keep_alive` cannot ping a peer as it is promoted."""
    stamped: list[float] = []
    peer = a_peer(id=9, version_message=a_parsed_version(), wtxidrelay_received=True)
    peer.ping_start = 0
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(
        promote_connection=lambda _: stamped.append(peer.ping_start), peer_db=peer_db
    )
    verack(node, b"", peer)
    assert stamped[0] > 0


def test_a_verack_from_an_inbound_peer_asks_it_for_no_addresses() -> None:
    """ISS 1166: Core sends `getaddr` to an outbound peer alone.

    So an inbound peer's `addr` has only the one token it started with.
    """
    peer = a_peer(
        version_message=a_parsed_version(), wtxidrelay_received=True, inbound=True
    )
    node = a_handshake_node(peer_db=PeerDB(cast("Chain", None), cast("Path", None)))
    verack(node, b"", peer)
    assert peer.status == P2pConnStatus.Connected
    assert commands(peer) == ["SendCmpct", "ping"]
    assert peer.addr_token_bucket == 1.0
    # ISS 1178: an inbound peer waits for its own addr, addrv2 or getaddr
    assert peer.addr_relay_enabled is False


@pytest.mark.parametrize("inbound", [False, True], ids=["dialled", "inbound"])
def test_a_version_sets_up_address_relay_with_a_peer_this_node_dialled(
    *, inbound: bool
) -> None:
    """ISS 1178: Core's `SetupAddressRelay`, `getaddr` and token top-up.

    In Core's `VERSION` handler, right after `verack`, for a peer this
    node dialled (ISS 1166); an inbound peer is asked nothing and keeps
    the one token it started with.
    """
    node = a_handshake_node()
    peer = a_peer(inbound=inbound)
    version(node, a_version(), peer)
    answer = ["WtxidRelay", "SendAddrV2", "Verack"]
    if inbound:
        assert commands(peer) == ["version", *answer]
    else:
        assert commands(peer) == [*answer, "GetAddr"]
        assert isinstance(peer.sent[3], GetAddr)
    assert peer.addr_relay_enabled is not inbound
    assert peer.addr_token_bucket == 1.0 + (0 if inbound else MAX_ADDR_TO_SEND)


def test_a_verack_below_short_ids_blocks_version_sends_no_sendcmpct() -> None:
    """ISS 1180: Core sends `sendcmpct` from `SHORT_IDS_BLOCKS_VERSION` up."""
    peer = a_peer(
        version_message=a_parsed_version(protocol=SHORT_IDS_BLOCKS_VERSION - 1),
        inbound=True,
    )
    node = a_handshake_node(peer_db=PeerDB(cast("Chain", None), cast("Path", None)))
    verack(node, b"", peer)
    assert peer.status == P2pConnStatus.Connected
    assert commands(peer) == ["ping"]


# No FeeFilter is sent from verack itself: DownloadManager.
# _send_due_feefilters (download_test.py) is what tells a peer this
# node's own relay floor, reached from Node.run's own loop rather than
# a one-time handshake action, matching Core's own MaybeSendFeefilter.
# btclib-org/btclib-node#275


def test_a_dialled_peer_is_recorded_as_answered_at_its_own_version() -> None:
    """ISS 1229: Core's `AddrMan::Good` runs in the `VERSION` handler.

    Not at this connection's own `verack`, which nothing here calls: a
    peer this node dialled is recorded once its `version` is kept, the
    same point Core's `net_processing.cpp` calls `Good` at (right after
    the `verack` this node just pushed, at bitcoin/bitcoin@f0de87f040,
    the v32.1 tag). #70: evidence this node dialled it and a socket
    answered, not the peer's own unauthenticated word for its address,
    and the live handshake's own services rather than whatever an
    earlier gossip of the same peer happened to carry.
    """
    # #70: evidence this node dialled it and a socket answered, not the
    # peer's own unauthenticated word for its address
    dialled = peer_address("1.2.3.4", 18444)
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    # gossiped first: `add_active_address` records a known endpoint alone
    peer_db.add_addresses([dialled])
    peer = a_peer(inbound=False, address=dialled)
    services = ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_WITNESS
    version(a_handshake_node(peer_db=peer_db), a_version(services=services), peer)
    (recorded,) = peer_db.active_addresses
    assert recorded.address == dialled.address
    assert recorded.port == dialled.port
    # the live handshake's own services, not whatever the address was
    # last recorded with
    assert recorded.services == services
    # and the connection's own address takes the same services, at the
    # endpoint it was dialled at, or manager.py's already-connected
    # check keeps comparing against a stale services value -- never
    # what a later gossip of this same peer draws back
    assert peer.address.services == services
    assert endpoint_key(peer.address) == endpoint_key(recorded)


@pytest.mark.parametrize(
    "refused",
    [
        a_version(protocol=MIN_PEER_PROTO_VERSION - 1),
        a_version(services=ServiceFlags.NODE_NETWORK),
    ],
    ids=["too old", "no witness"],
)
def test_a_dialled_peer_refused_in_version_is_not_recorded(refused: bytes) -> None:
    """ISS 1229: Core's own refusals return ahead of `AddrMan::Good`.

    `nVersion < MIN_PEER_PROTO_VERSION` and a missing desired service
    both disconnect and return before `ProcessMessage`'s own `VERSION`
    handling reaches `m_addrman.Good` (`net_processing.cpp:4049`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag); this tree's own two
    matching refusals, above, return before the same point. The peer is
    one this node drew itself, the only kind Core's
    `ExpectServicesFromConn` refuses for a missing service.
    """
    dialled = peer_address("1.2.3.4", 18444)
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    # known, so that it would be recorded if this refusal did not stop it
    peer_db.add_addresses([dialled])
    peer = a_peer(inbound=False, automatic=True, address=dialled)
    version(a_handshake_node(peer_db=peer_db), refused, peer)
    assert peer_db.active_addresses == []


def test_an_inbound_peer_completing_version_is_not_recorded() -> None:
    """ISS 1229: `version`'s own recording is `not conn.inbound`-gated too.

    `AddrMan::Good` runs under `!pfrom.IsInboundConn()` alone
    (`net_processing.cpp:4049`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag); an inbound peer reaches the same point in this callback --
    none of `_refuses`'s checks single it out -- and must still not be
    recorded, which nothing calling `verack` on an inbound peer alone
    can show, since this callback never reaches that point for one.
    """
    accepted = peer_address("1.2.3.4", 18444)
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    # known, so that it would be recorded if the inbound exclusion did not
    peer_db.add_addresses([accepted])
    peer = a_peer(inbound=True, address=accepted)
    version(a_handshake_node(peer_db=peer_db), a_version(), peer)
    assert peer_db.active_addresses == []


def test_an_inbound_handshake_keeps_its_own_address_and_is_not_recorded() -> None:
    """ISS 1229: Core calls `AddrMan::Good` for a peer it dialled alone.

    An inbound connection proves only that the peer reaches this node,
    not that this node can reach it back, so its endpoint stays out of
    the answered table even where the gossiped table already holds it.
    `conn.address` stays the socket's, the ephemeral port included, as
    Core's `CNode::addr` does -- `verack` does not move it to the port
    the peer's `version` names, `manager.py`'s `already_connected`
    comparing by host and not needing it (ISS 1304).
    """
    accepted = peer_address("1.2.3.4", 55555)
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    # both endpoints known, so that either would be recorded if asked
    peer_db.add_addresses([accepted, replace(accepted, port=8333)])
    peer = a_peer(
        version_message=a_parsed_version(addr_from_port=8333),
        wtxidrelay_received=True,
        inbound=True,
        address=accepted,
    )
    verack(a_handshake_node(peer_db=peer_db), b"", peer)
    assert peer.address == accepted
    assert peer_db.active_addresses == []


@pytest.mark.parametrize(
    ("host", "endpoint"),
    [
        ("1.2.3.4", "1.2.3.4:18444"),
        ("::ffff:1.2.3.4", "1.2.3.4:18444"),
        ("2001:db8::1", "[2001:db8::1]:18444"),
    ],
    ids=["ipv4", "v4-mapped", "ipv6"],
)
def test_the_handshake_logs_the_endpoint_getpeerinfo_answers_with(
    host: str, endpoint: str
) -> None:
    """The connected-peer log line uses `getpeername`'s own host, IPv4 or IPv6.

    A v4-mapped IPv6 address is logged as the plain IPv4 form
    `getpeerinfo` would answer with, and a genuine IPv6 host is
    bracketed the way an endpoint with a port needs to be.
    """
    logged, info = log_recorder()
    node = a_handshake_node(peer_db=PeerDB(cast("Chain", None), cast("Path", None)))
    node.logger.info = info
    peer = a_peer(
        version_message=a_parsed_version(),
        wtxidrelay_received=True,
        client=SimpleNamespace(getpeername=lambda: (host, 18444)),
    )
    verack(node, b"", peer)
    assert logged == [f"Connected to {endpoint}, connection 0"]


def test_the_handshake_asks_the_socket_for_the_peer_once() -> None:
    """`getpeername` is called exactly once while completing a handshake.

    A second lookup is a second chance for the peer to have gone,
    raising `OSError` where the first answered.
    """
    # A second lookup is a second chance for the peer to have gone,
    # raising OSError where the first answered.
    sockaddr = ("1.2.3.4", 18444)
    lookups: list[tuple[str, int]] = []

    def getpeername() -> tuple[str, int]:
        lookups.append(sockaddr)
        return sockaddr

    peer = a_peer(
        version_message=a_parsed_version(),
        wtxidrelay_received=True,
        client=SimpleNamespace(getpeername=getpeername),
    )
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    verack(a_handshake_node(peer_db=peer_db), b"", peer)
    assert lookups == [sockaddr]


def test_a_verack_before_the_version_is_ignored() -> None:
    """ISS 1133: a `verack` ahead of `version` is ignored, as in Core.

    Nothing promoted, and the peer neither dropped nor discouraged.
    """
    promoted: list[int] = []
    node = a_handshake_node(promote_connection=promoted.append)
    peer = a_peer(wtxidrelay_received=True)
    verack(node, b"", peer)
    assert not peer.stopped
    assert peer.status == P2pConnStatus.Open
    assert not promoted
    assert not node.p2p_manager.discouraged


def test_a_verack_from_a_peer_that_never_asked_for_wtxid_relay_completes() -> None:
    """ISS 1183: a peer that skipped `wtxidrelay` is kept, as Core keeps it.

    Promoted and not stopped: its transactions are relayed by txid.
    """
    promoted: list[int] = []
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(promote_connection=promoted.append, peer_db=peer_db)
    peer = a_peer(id=3, version_message=a_parsed_version())
    verack(node, b"", peer)
    assert peer.status == P2pConnStatus.Connected
    assert not peer.stopped
    assert promoted == [3]


def test_the_flags_a_peer_sets_on_this_connection() -> None:
    """`wtxidrelay`, `sendaddrv2` and `sendheaders` each set their own flag.

    None of the three carries a payload; receiving one at all is what
    the flag records.
    """
    peer = a_peer(version_message=a_parsed_version())
    wtxidrelay(a_handshake_node(), b"", peer)
    sendaddrv2(a_handshake_node(), b"", peer)
    sendheaders(a_handshake_node(), b"", peer)
    assert peer.wtxidrelay_received
    assert peer.prefer_addressv2
    assert peer.prefers_headers


def test_sendaddrv2_ahead_of_version_is_ignored() -> None:
    """ISS 2334: Core ignores every message received ahead of `version`."""
    peer = a_peer()
    sendaddrv2(a_handshake_node(), b"", peer)
    assert not peer.prefer_addressv2


@pytest.mark.parametrize(
    ("payload", "requested"),
    [
        (SendCmpct(announce=True, version=2).serialize(), True),
        (SendCmpct(announce=False, version=2).serialize(), False),
        (SendCmpct(announce=True, version=2).serialize() + b"\x00", True),
    ],
    ids=["high", "low", "trailing"],
)
def test_a_sendcmpct_of_version_two_records_the_peer_s_choice(
    payload: bytes,
    requested: bool,  # noqa: FBT001
) -> None:
    """The announce octet is whether this node was chosen high-bandwidth.

    Core's `SENDCMPCT` handler sets `m_requested_hb_cmpctblocks` from it
    (btclib-org/btclib-node#1223), and `m_provides_cmpctblocks` either way.
    """
    peer = a_peer(requested_hb_cmpctblocks=not requested)
    sendcmpct(a_handshake_node(), payload, peer)
    assert peer.requested_hb_cmpctblocks is requested
    assert peer.provides_cmpctblocks


def test_a_sendcmpct_announce_octet_above_one_is_misbehaving() -> None:
    """Core's `sendcmpct_hb` is a `uint8_t`, not a `bool`: above one is refused.

    Checked ahead of the version, as Core's own order is
    (`net_processing.cpp:4172-4178`, at bitcoin/bitcoin@f0de87f040, the
    v32.1 tag; btclib-org/btclib-node#1223).
    """
    peer = a_peer(requested_hb_cmpctblocks=False)
    with pytest.raises(MisbehavingError, match="invalid sendcmpct announce field"):
        sendcmpct(a_handshake_node(), b"\x02" + (2).to_bytes(8, "little"), peer)
    assert not peer.requested_hb_cmpctblocks
    with pytest.raises(MisbehavingError):
        sendcmpct(a_handshake_node(), b"\x02" + (1).to_bytes(8, "little"), peer)


# a fixed random key, as `assert_secret_free` asks of a secret it is fed
_KEY = bytes.fromhex("28c462a995a1734856dab92d95c87ad8cc43fef4a09a047506d2c9319935e107")


def test_a_sendcmpct_announce_octet_is_refused_without_its_value() -> None:
    """The refusal is Core's text, which prints no value.

    `assert_secret_free` looks for pieces whose length `WINDOW` gives, so
    the octet fed, in decimal and in hex, is looked for as a secret of its
    own. It is not fed as bytes: the `repr` of a printable octet is one
    character, which a clean text can hold.
    """
    fed = _KEY[:1]
    assert fed[0] > 1
    with pytest.raises(MisbehavingError) as refusal:
        sendcmpct(a_handshake_node(), fed + (2).to_bytes(8, "little"), a_peer())
    assert list(chained(refusal.value)) == [refusal.value]
    assert_secret_free(refusal.value, [_KEY, str(fed[0]), fed.hex()])
    assert str(refusal.value) == "invalid sendcmpct announce field"


def test_a_sendcmpct_of_another_version_is_ignored() -> None:
    """Core returns before recording anything for a version other than 2."""
    peer = a_peer(requested_hb_cmpctblocks=True)
    sendcmpct(
        a_handshake_node(), SendCmpct(announce=False, version=1).serialize(), peer
    )
    assert peer.requested_hb_cmpctblocks
    peer = a_peer()
    sendcmpct(a_handshake_node(), SendCmpct(announce=True, version=1).serialize(), peer)
    assert not peer.requested_hb_cmpctblocks
    assert not peer.provides_cmpctblocks


def test_a_short_sendcmpct_is_refused() -> None:
    """A payload short of its nine octets raises, as Core's read throws."""
    peer = a_peer()
    with pytest.raises(BTClibValueError, match="sendcmpct payload of 8 bytes"):
        sendcmpct(a_handshake_node(), b"\x01" + bytes(7), peer)
    assert not peer.requested_hb_cmpctblocks


def test_a_feefilter_lands_on_the_connection() -> None:
    """An ordinary `feefilter` sets `peer.feefilter` to the rate it carries."""
    peer = a_peer()
    feefilter(a_handshake_node(), FeeFilter(500).serialize(), peer)
    assert peer.feefilter == 500


def test_a_feefilter_with_octets_past_its_rate_lands_on_the_connection() -> None:
    """ISS 2097: Core's `FEEFILTER` reads the rate, and nothing after it."""
    peer = a_peer()
    feefilter(a_handshake_node(), FeeFilter(500).serialize() + b"\x00", peer)
    assert peer.feefilter == 500


@pytest.mark.parametrize(
    "feerate",
    [-500, sats_from_btc(Decimal(21_000_000)) + 1],
    ids=["negative", "above-max-money"],
)
def test_a_feefilter_outside_the_money_range_leaves_the_filter_in_place(
    feerate: int,
) -> None:
    """A `feefilter` outside MoneyRange keeps the peer's earlier filter.

    Core assigns a received rate only within MoneyRange (net_processing.cpp's
    NetMsgType::FEEFILTER, at bitcoin/bitcoin@f0de87f040, the v32.1 tag), so
    a rate outside it neither sets a filter nor clears the one the peer sent
    before.
    """
    peer = a_peer()
    feefilter(a_handshake_node(), FeeFilter(1000).serialize(), peer)
    feefilter(a_handshake_node(), FeeFilter(feerate).serialize(), peer)
    assert peer.feefilter == 1000


def test_a_feefilter_at_the_edge_of_the_money_range_is_kept() -> None:
    """A `feefilter` naming exactly MAX_MONEY is kept, the bound inclusive."""
    # the bound is inclusive, so exactly MAX_MONEY is still a filter
    peer = a_peer()
    at_the_edge = sats_from_btc(Decimal(21_000_000))
    feefilter(a_handshake_node(), FeeFilter(at_the_edge).serialize(), peer)
    assert peer.feefilter == at_the_edge


def test_a_wtxidrelay_below_wtxid_relay_version_is_ignored() -> None:
    """ISS 1180: Core ignores it at a common version below 70016."""
    old = a_parsed_version(protocol=WTXID_RELAY_VERSION - 1)
    peer = a_peer(version_message=old)
    wtxidrelay(a_handshake_node(), b"", peer)
    assert not peer.wtxidrelay_received


@pytest.mark.parametrize(
    "payload",
    [
        Feature(b"BIP999", b"\x01").serialize(),
        Feature(b"B" * 80, bytes(512)).serialize(),
        Feature(b"BIP9").serialize(),
    ],
    ids=["BIP999", "at the bounds", "empty data"],
)
def test_a_feature_at_feature_version_is_ignored(payload: bytes) -> None:
    """ISS 2250: Core v32.1 ignores a well-formed `feature` it does not know."""
    peer = a_peer(version_message=a_parsed_version(protocol=FEATURE_VERSION))
    node = a_handshake_node()
    feature(node, payload, peer)
    assert not peer.stopped
    assert not peer.sent
    assert not node.p2p_manager.discouraged


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x03BIP\x00",
        b"\x51" + b"B" * 81 + b"\x00",
        b"\x06BIP999\xfd\x01\x02" + bytes(513),
        Feature(b"BIP999").serialize() + b"\x00",
        b"\xfd\x06\x00BIP999\x00",
        b"\x06BIP999",
    ],
    ids=[
        "empty",
        "id of 3",
        "id of 81",
        "data of 513",
        "trailing octet",
        "non-canonical length",
        "no data",
    ],
)
def test_a_feature_payload_core_refuses_drops_the_peer(payload: bytes) -> None:
    """ISS 2250: Core v32.1 drops the peer, undiscouraged, as measured."""
    peer = a_peer(version_message=a_parsed_version(protocol=FEATURE_VERSION))
    node = a_handshake_node()
    feature(node, payload, peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged


def test_a_feature_below_feature_version_drops_the_peer() -> None:
    """ISS 2250: Core v32.1 drops a peer at a common version below 70017."""
    peer = a_peer(version_message=a_parsed_version(protocol=70016))
    node = a_handshake_node()
    feature(node, Feature(b"BIP999").serialize(), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged


def test_a_feature_ahead_of_version_is_ignored() -> None:
    """Core's `ProcessMessage` ignores any message ahead of `version`."""
    peer = a_peer()
    feature(a_handshake_node(), b"", peer)
    assert not peer.stopped


def test_a_ping_is_answered_with_the_nonce_it_carried() -> None:
    """A `ping` is answered with a `pong` carrying the same nonce back."""
    peer = a_peer(version_message=a_parsed_version(protocol=BIP0031_VERSION + 1))
    ping(a_handshake_node(), Ping(1234).serialize(), peer)
    (answer,) = peer.sent
    assert isinstance(answer, Pong)
    assert answer.nonce == 1234


def test_a_ping_reads_its_nonce_off_the_first_eight_octets() -> None:
    """ISS 2086: octets past the nonce are ignored, as Core's `PING` does."""
    peer = a_peer(version_message=a_parsed_version(protocol=BIP0031_VERSION + 1))
    ping(a_handshake_node(), Ping(1234).serialize() + b"\xff", peer)
    (answer,) = peer.sent
    assert isinstance(answer, Pong)
    assert answer.nonce == 1234


@pytest.mark.parametrize("payload", [b"", Ping(1234).serialize()])
def test_a_ping_at_bip31_or_below_is_not_answered(payload: bytes) -> None:
    """ISS 1180: Core answers a `ping` only above `BIP0031_VERSION`.

    Such a `ping` carries no nonce, and Core reads none from it.
    """
    peer = a_peer(version_message=a_parsed_version(protocol=BIP0031_VERSION))
    ping(a_handshake_node(), payload, peer)
    assert not peer.sent


def test_a_pong_answering_our_ping_is_a_latency_measurement() -> None:
    """A `pong` carrying the outstanding nonce clears it and records a latency.

    `ping_sent` and `ping_nonce` are reset to zero once answered, so a
    second, unrelated `pong` cannot be mistaken for answering the same
    round trip again. The round trip ends when the `pong` was read off
    the socket, as Core's `ping_end = time_received`, however long ago
    that was when the callback runs.
    """
    node = a_handshake_node()
    peer = a_peer(ping_sent=100.0, ping_nonce=1234, time_received=100.5)
    pong(node, Pong(1234).serialize(), peer)
    assert peer.latency == 0.5
    assert peer.ping_sent == 0
    assert peer.ping_nonce == 0
    assert not peer.stopped
    assert not node.p2p_manager.discouraged
    # the lowest round trip is what eviction reads, and a slower one
    # later does not raise it (ISS 1064)
    assert peer.min_ping_time == peer.latency
    fastest = peer.min_ping_time
    peer.ping_sent, peer.ping_nonce, peer.time_received = 200.0, 99, 205.0
    pong(node, Pong(99).serialize(), peer)
    assert peer.latency > fastest
    assert peer.min_ping_time == fastest


def test_a_pong_arriving_before_its_ping_by_the_clock_records_no_round_trip() -> None:
    """ISS 1064: a negative round trip finishes the ping and records nothing.

    Core's `ProcessMessage` calls `PongReceived` only for
    `ping_time.count() >= 0`; a wall clock stepped back between the
    `ping` and its `pong` is what reaches this here.
    """
    node = a_handshake_node()
    peer = a_peer(ping_sent=160.0, ping_nonce=1234, time_received=100.0)
    pong(node, Pong(1234).serialize(), peer)
    assert peer.ping_sent == 0
    assert peer.ping_nonce == 0
    assert peer.latency == 0
    assert peer.min_ping_time == math.inf
    assert not peer.stopped


def test_a_pong_with_the_wrong_nonce_leaves_the_ping_outstanding() -> None:
    """ISS 1133: a mismatched nonce is ignored, the `ping` still outstanding.

    Core's `PONG` logs "Nonce mismatch" and punishes nobody. The `pong`
    that does match finishes the `ping` afterwards.
    """
    node = a_handshake_node()
    sent = time.time()
    peer = a_peer(ping_sent=sent, ping_nonce=1234, time_received=sent + 1)
    pong(node, Pong(4321).serialize(), peer)
    assert not peer.stopped
    assert not node.p2p_manager.discouraged
    assert (peer.ping_sent, peer.ping_nonce) == (sent, 1234)
    pong(node, Pong(1234).serialize(), peer)
    assert (peer.ping_sent, peer.ping_nonce) == (0, 0)
    assert peer.latency == 1


@pytest.mark.parametrize(
    "payload",
    [Pong(0).serialize(), b"\x01" * 7, Pong(0).serialize() + b"\x01"],
    ids=["a zero nonce", "a short payload", "a zero nonce and a trailing octet"],
)
def test_a_pong_with_no_nonce_finishes_the_ping_unrecorded(payload: bytes) -> None:
    """ISS 1133: a zero nonce, or none at all, finishes the `ping` unmeasured.

    Core's `PONG` cancels the ping for "Nonce zero" and "Short payload",
    punishing nobody, and reads the nonce off the payload's first eight
    octets whatever follows them.
    """
    node = a_handshake_node()
    peer = a_peer(ping_sent=100.0, ping_nonce=1234, time_received=100.5)
    pong(node, payload, peer)
    assert (peer.ping_sent, peer.ping_nonce) == (0, 0)
    assert peer.latency == 0
    assert not peer.stopped
    assert not node.p2p_manager.discouraged


def test_a_pong_reads_its_nonce_off_the_first_eight_octets() -> None:
    """ISS 1133: octets past the nonce are ignored, as Core's `PONG` does."""
    node = a_handshake_node()
    peer = a_peer(ping_sent=100.0, ping_nonce=1234, time_received=100.5)
    pong(node, Pong(1234).serialize() + b"\x01", peer)
    assert peer.latency == 0.5


def test_a_pong_nobody_pinged_for_is_ignored() -> None:
    """A `pong` with no `ping` outstanding at all is ignored, not discouraged.

    `ping_nonce` starts at zero, so there is no outstanding round trip
    to mismatch against.
    """
    node = a_handshake_node()
    peer = a_peer()
    pong(node, Pong(1234).serialize(), peer)
    assert not peer.stopped
    assert peer.latency == 0
    assert not node.p2p_manager.discouraged


def test_the_addresses_a_peer_sends_are_kept() -> None:
    """Both `addr` and `addrv2` land the same addresses in the peer database.

    BIP155's record either way, the addr version 1 entry being
    translated back into one, and `_as_stored`'s own timestamp: `1.2.3.4`
    is `a_gossiping_peer()`'s own address, so it lands with no penalty,
    and `1.2.3.5` pays the two-hour one.
    """
    given = [a_gossiped_address("1.2.3.4"), a_gossiped_address("1.2.3.5")]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in given])),
        (addrv2, AddrV2(given)),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        callback(node, message.serialize(), a_gossiping_peer())
        assert peer_db.addresses == {_as_stored(address) for address in given}


def test_a_recent_routable_address_is_relayed() -> None:
    """ISS 1867: `RelayAddress` is called for what a small message gossips."""
    node = a_handshake_node()
    peer = a_gossiping_peer()
    address = a_gossiped_address("8.8.8.8")
    addrv2(node, AddrV2([address]).serialize(), peer)
    assert node.p2p_manager.relayed == [(peer, address)]


@pytest.mark.parametrize(
    "reason",
    ["stale", "unroutable", "getaddr unanswered", "message too large", "discouraged"],
)
def test_an_address_core_does_not_relay_is_not_relayed(reason: str) -> None:
    """ISS 1867: recent, routable, not a dump, and no `getaddr` unanswered."""
    node = a_handshake_node(discouraged_hosts=["8.8.8.8"])
    peer = a_gossiping_peer()
    address = a_gossiped_address("8.8.8.8" if reason == "discouraged" else "8.8.4.4")
    others = []
    if reason == "getaddr unanswered":
        peer.getaddr_sent = True
    elif reason == "message too large":
        others = [a_gossiped_address(f"8.8.{n}.1") for n in range(10, 20)]
    elif reason == "stale":
        address = replace(address, timestamp=int(time.time()) - 601)
    elif reason == "unroutable":
        address = a_gossiped_address("192.168.1.1")
    addrv2(node, AddrV2([address, *others]).serialize(), peer)
    relayed = node.p2p_manager.relayed
    assert not [a for _, a in relayed if a == address]


def test_a_message_of_ten_is_relayed_and_of_eleven_is_not() -> None:
    """ISS 1867: `vAddr.size() <= 10`."""
    given = [a_gossiped_address(f"8.8.{n}.1") for n in range(11)]
    node = a_handshake_node()
    addrv2(node, AddrV2(given[:10]).serialize(), a_gossiping_peer())
    assert len(node.p2p_manager.relayed) == 10
    addrv2(node, AddrV2(given).serialize(), a_gossiping_peer())
    assert len(node.p2p_manager.relayed) == 10


def test_a_short_message_ends_the_wait_for_the_getaddr_answer() -> None:
    """ISS 1867: `m_getaddr_sent` is cleared by a message of under 1000."""
    node = a_handshake_node()
    peer = a_gossiping_peer(getaddr_sent=True)
    addrv2(node, AddrV2([a_gossiped_address("8.8.8.8")]).serialize(), peer)
    assert peer.getaddr_sent is False


def test_a_full_getaddr_answer_leaves_the_wait_for_more() -> None:
    """ISS 1867: a message of 1000 is not taken to be the whole answer."""
    node = a_handshake_node()
    peer = a_gossiping_peer(getaddr_sent=True)
    given = [
        a_gossiped_address(f"8.{n // 250 + 1}.{n % 250}.1")
        for n in range(MAX_ADDR_TO_SEND)
    ]
    addrv2(node, AddrV2(given).serialize(), peer)
    assert peer.getaddr_sent is True


def test_a_version_marks_the_getaddr_it_sends_as_unanswered() -> None:
    """ISS 1867: `m_getaddr_sent` is set where `GETADDR` is sent."""
    node = a_handshake_node()
    outbound = a_peer(inbound=False)
    inbound = a_peer(inbound=True)
    version(node, a_version(), outbound)
    version(node, a_version(), inbound)
    assert outbound.getaddr_sent is True
    assert inbound.getaddr_sent is False


def test_an_inbound_peer_s_self_announcement_costs_no_penalty_port_aside() -> None:
    """#1380: an inbound peer's own port is an ephemeral one.

    `conn.address` for an inbound connection keeps the peer's ephemeral
    TCP source port from `sock.accept()`'s own peername -- `version`'s
    own handler rewrites `conn.address` for an outbound connection alone
    -- while what a peer gossips about itself names its own listening
    port instead, `18444` here against an inbound source on an unrelated
    ephemeral one, `54321`. Core's own comparison never sees either
    port (`AddrManImpl::AddSingle`'s `addr == source` slices `addr` down
    to its `CNetAddr` base before `CNetAddr::operator==` ever runs,
    `src/addrman.cpp` and `src/netaddress.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag), so the exemption still
    has to apply here.
    """
    source = peer_address("1.2.3.4", 54321)
    announced = a_gossiped_address("1.2.3.4")
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(peer_db=peer_db)
    peer = a_gossiping_peer(inbound=True, address=source)
    message = AddrV2([announced])
    addrv2(node, message.serialize(), peer)
    assert peer_db.addresses == {_as_stored(announced, source=source)}


def test_an_addr_fetch_peer_is_stopped_once_it_answers_with_more_than_one() -> None:
    """ISS 1284: "to avoid disconnecting on self-announcements", Core's line.

    Both addresses still land in the table -- Core's own `m_addrman.Add`
    runs before the disconnect check -- through `addr` and `addrv2` alike.
    """
    given = [a_gossiped_address("1.2.3.4"), a_gossiped_address("1.2.3.5")]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in given])),
        (addrv2, AddrV2(given)),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        peer = a_gossiping_peer(addr_fetch=True)
        callback(node, message.serialize(), peer)
        assert peer.stopped
        assert peer_db.addresses == {_as_stored(address) for address in given}


def test_an_addr_fetch_peer_answering_with_one_address_is_kept() -> None:
    """The negative half: "self-announcements" are exactly one address."""
    given = [a_gossiped_address("1.2.3.4")]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in given])),
        (addrv2, AddrV2(given)),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        peer = a_gossiping_peer(addr_fetch=True)
        callback(node, message.serialize(), peer)
        assert not peer.stopped


def test_an_ordinary_peer_answering_with_more_than_one_is_not_stopped() -> None:
    """The other negative half: only an addr-fetch connection drops this way."""
    given = [a_gossiped_address("1.2.3.4"), a_gossiped_address("1.2.3.5")]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in given])),
        (addrv2, AddrV2(given)),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        peer = a_gossiping_peer()
        callback(node, message.serialize(), peer)
        assert not peer.stopped


@pytest.mark.parametrize(
    "offset",
    [None, 24 * 3600],
    ids=["at or before 3 March 1973", "a day ahead"],
)
def test_an_implausible_gossiped_time_is_five_days_back(offset: int | None) -> None:
    """ISS 1605: an implausible gossiped time is re-dated.

    Core's `ADDR` handler does it for a time at or before 3 March 1973,
    or ahead of the clock.

    Five days back, then the two-hour penalty as for any gossip, so the
    address is not terrible and is served.
    """
    now = int(time.time())
    stamp = 50 if offset is None else now + offset
    given = [
        peer_address(
            "1.2.3.5", 18444, timestamp=stamp, services=ServiceFlags.NODE_NETWORK
        )
    ]
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(peer_db=peer_db)
    addrv2(node, AddrV2(given).serialize(), a_gossiping_peer())
    (row,) = peer_db.addresses
    expected = now - 5 * 24 * 3600 - address_module._GOSSIP_TIME_PENALTY
    assert abs(row.timestamp - expected) <= 2
    assert peer_db.get_addr(0, 0) == [row]


@pytest.mark.parametrize(
    ("stamp", "redated"), [(100_000_000, True), (100_000_001, False)]
)
def test_the_gossiped_time_bound_of_1973_is_inclusive(
    stamp: int, *, redated: bool
) -> None:
    """ISS 1605: Core's bound is `nTime <= 100000000`, 3 March 1973."""
    given = [peer_address("1.2.3.5", 18444, timestamp=stamp, services=1)]
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    addrv2(
        a_handshake_node(peer_db=peer_db),
        AddrV2(given).serialize(),
        a_gossiping_peer(),
    )
    (row,) = peer_db.addresses
    if redated:
        assert row.timestamp > int(time.time()) - 6 * 24 * 3600
    else:
        assert row.timestamp == stamp - address_module._GOSSIP_TIME_PENALTY


def test_a_gossiped_time_ten_minutes_ahead_is_kept() -> None:
    """ISS 1605: only a time over ten minutes ahead of the clock is replaced."""
    now = int(time.time())
    given = [peer_address("1.2.3.5", 18444, timestamp=now + 300, services=1)]
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    addrv2(
        a_handshake_node(peer_db=peer_db),
        AddrV2(given).serialize(),
        a_gossiping_peer(),
    )
    (row,) = peer_db.addresses
    assert row.timestamp == now + 300 - address_module._GOSSIP_TIME_PENALTY


def test_a_discouraged_host_gossiped_is_not_stored() -> None:
    """ISS 1089: Core's `ADDR`/`ADDRV2` loop skips a discouraged host.

    Through `addr` and `addrv2` alike, whatever port it is gossiped on.
    """
    kept = a_gossiped_address("1.2.3.4")
    discouraged = a_gossiped_address("1.2.3.5")
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in (kept, discouraged)])),
        (addrv2, AddrV2([kept, discouraged])),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db, discouraged_hosts=["1.2.3.5"])
        callback(node, message.serialize(), a_gossiping_peer())
        assert peer_db.addresses == {_as_stored(kept)}


def test_a_banned_host_gossiped_is_not_stored() -> None:
    """Core's `ADDR`/`ADDRV2` loop skips a banned host, by subnet."""
    kept = a_gossiped_address("1.2.3.4")
    banned = a_gossiped_address("5.6.7.8")
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in (kept, banned)])),
        (addrv2, AddrV2([kept, banned])),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db, banned=["5.6.7.0/24"])
        callback(node, message.serialize(), a_gossiping_peer())
        assert peer_db.addresses == {_as_stored(kept)}


def test_the_addresses_kept_are_counted_per_peer() -> None:
    """ISS 1105: Core's `m_addr_processed`, which a discouraged host is not.

    Through `addr` and `addrv2` alike, and added up across messages.
    """
    kept = [a_gossiped_address(f"1.2.3.{n}") for n in (1, 2)]
    discouraged = a_gossiped_address("1.2.3.5")
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in (*kept, discouraged)])),
        (addrv2, AddrV2([*kept, discouraged])),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db, discouraged_hosts=["1.2.3.5"])
        peer = a_gossiping_peer()
        callback(node, message.serialize(), peer)
        assert peer.stats.addr_processed == len(kept)
        callback(node, message.serialize(), peer)
        assert peer.stats.addr_processed == 2 * len(kept)


def test_an_address_of_no_full_node_is_neither_stored_nor_counted() -> None:
    """ISS 1163: Core skips an address with neither `NODE_NETWORK` flag.

    Neither `NODE_NETWORK` nor `NODE_NETWORK_LIMITED`, through `addr`
    and `addrv2` alike: not stored and not in `addr_processed`.
    """
    kept = [
        a_gossiped_address("1.2.3.1", ServiceFlags.NODE_NETWORK),
        a_gossiped_address("1.2.3.2", ServiceFlags.NODE_NETWORK_LIMITED),
    ]
    skipped = [
        a_gossiped_address("1.2.3.3", ServiceFlags.NODE_WITNESS),
        a_gossiped_address("1.2.3.4", ServiceFlags.NODE_NONE),
    ]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in (*kept, *skipped)])),
        (addrv2, AddrV2([*kept, *skipped])),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        peer = a_gossiping_peer()
        callback(node, message.serialize(), peer)
        assert peer_db.addresses == {_as_stored(address) for address in kept}
        assert peer.stats.addr_processed == len(kept)
        assert peer.stats.addr_rate_limited == 0


def test_what_a_peer_sends_past_its_tokens_is_dropped_and_counted() -> None:
    """ISS 1166: one token to a fresh peer, the rest in `addr_rate_limited`.

    Through `addr` and `addrv2` alike, a peer this node has not yet sent
    its `getaddr` holding the one token Core starts `m_addr_token_bucket`
    at.
    """
    given = [a_gossiped_address(f"1.2.3.{n}") for n in (1, 2, 3)]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in given])),
        (addrv2, AddrV2(given)),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        peer = a_peer()
        callback(node, message.serialize(), peer)
        assert len(peer_db.addresses) == 1
        assert peer_db.addresses <= {_as_stored(a) for a in given}
        assert peer.stats.addr_processed == 1
        assert peer.stats.addr_rate_limited == len(given) - 1


def test_a_token_is_spent_ahead_of_the_other_filters() -> None:
    """ISS 1166: Core's rate limit comes first, then services, then discouraged.

    One token and two addresses the later filters skip: the second is
    counted rate-limited whichever the shuffle puts first, where a token
    spent only on what those filters keep would leave none so.
    """
    no_services = [
        a_gossiped_address(f"1.2.3.{n}", ServiceFlags.NODE_NONE) for n in (1, 2)
    ]
    discouraged = [a_gossiped_address("1.2.3.5"), a_gossiped_address("1.2.3.6")]
    for given in (no_services, discouraged):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(
            peer_db=peer_db, discouraged_hosts=["1.2.3.5", "1.2.3.6"]
        )
        peer = a_peer()
        addrv2(node, AddrV2(given).serialize(), peer)
        assert not peer_db.addresses
        assert peer.stats.addr_processed == 0
        assert peer.stats.addr_rate_limited == 1


def test_the_message_is_shuffled_before_its_tokens_are_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1166: Core shuffles, so the peer's order picks no survivor."""

    class Reversing:
        """A `SystemRandom` whose shuffle reverses, standing in for a draw."""

        def shuffle(self, items: list[Any]) -> None:
            """Reverse `items` in place."""
            items.reverse()

    monkeypatch.setattr(secrets, "SystemRandom", Reversing)
    first, last = a_gossiped_address("1.2.3.1"), a_gossiped_address("1.2.3.2")
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(peer_db=peer_db)
    addrv2(node, AddrV2([first, last]).serialize(), a_peer())
    assert peer_db.addresses == {_as_stored(last)}


@pytest.mark.parametrize(
    ("bucket", "since", "processed", "left"),
    [
        # 0.1 a second: twenty seconds is two tokens, for two of three
        (0.0, 20.0, 2, 0.0),
        # the refill stops at `MAX_ADDR_TO_SEND`
        (0.0, 1e6, 3, MAX_ADDR_TO_SEND - 3),
        # a bucket above it, as `version` leaves one, is not refilled
        (MAX_ADDR_TO_SEND + 1.0, 1e6, 3, MAX_ADDR_TO_SEND - 2),
        # a clock gone backwards refills nothing and takes nothing away
        (1.5, -100.0, 1, 0.5),
    ],
)
def test_tokens_refill_at_core_s_rate_up_to_its_ceiling(
    monkeypatch: pytest.MonkeyPatch,
    bucket: float,
    since: float,
    processed: int,
    left: float,
) -> None:
    """ISS 1166: Core's `MAX_ADDR_RATE_PER_SECOND` and its ceiling.

    `since` is how long before this message the bucket was last topped up.
    """
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    given = [a_gossiped_address(f"1.2.3.{n}") for n in (1, 2, 3)]
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(peer_db=peer_db)
    peer = a_peer(addr_token_bucket=bucket, addr_token_timestamp=now - since)
    addrv2(node, AddrV2(given).serialize(), peer)
    assert peer.stats.addr_processed == processed
    assert peer.stats.addr_rate_limited == len(given) - processed
    assert peer.addr_token_bucket == pytest.approx(left)
    assert peer.addr_token_timestamp == now


def test_an_octet_past_an_addr_or_addrv2_no_longer_costs_the_peer() -> None:
    """A trailing octet on `addr` or `addrv2` is parsed past, gossip kept.

    ISS 149: Core reads the entries and nothing after them, as
    `callbacks._fields` says.
    """
    given = [a_gossiped_address("1.2.3.4")]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in given])),
        (addrv2, AddrV2(given)),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        peer = a_peer()
        callback(node, message.serialize() + b"\x00", peer)
        assert peer_db.addresses == {_as_stored(address) for address in given}
        assert not peer.stopped
        # ISS 1178: Core's `SetupAddressRelay`, for any addr or addrv2
        assert peer.addr_relay_enabled is True


def test_an_octet_past_an_addr_or_addrv2_ignored_raises_nothing() -> None:
    """ISS 2097: a block-relay-only peer's gossip is parsed, octet included.

    And then ignored, as `_refuses_addr_relay` says.
    """
    given = [a_gossiped_address("1.2.3.4")]
    for callback, message in (
        (addr, Addr([addr_entry(address) for address in given])),
        (addrv2, AddrV2(given)),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        callback(node, message.serialize() + b"\x00", a_peer(block_relay=True))
        assert not peer_db.addresses


def test_an_address_of_a_network_nobody_here_has_heard_of_costs_nothing() -> None:
    """An addrv2 network id nobody recognizes is dropped, and the peer kept.

    A network id read as an enumeration over the ids BIP155 assigns
    would make a yggdrasil peer raise out of the parser, and p2p.main
    would turn that into a disconnect. The whole point of the format is
    that a new network needs no new message. Not stored either, as Core
    decodes such an address as one `IsValid` refuses and its addrman
    refuses it for that (ISS 1091).
    """
    full_node = ServiceFlags.NODE_NETWORK
    yggdrasil = NetworkAddressV2(0, full_node, 7, b"\x02" + b"\x22" * 15, 18444)
    unassigned = NetworkAddressV2(0, full_node, 250, b"\x33" * 8, 18444)
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(peer_db=peer_db)
    peer = a_gossiping_peer()
    addrv2(node, AddrV2([yggdrasil, unassigned]).serialize(), peer)
    # past every filter ahead of `AddrMan`, which is what refuses them
    assert peer.stats.addr_processed == 2
    assert not peer_db.addresses
    assert not peer.stopped


def test_a_notfound_is_logged_at_debug_as_a_count_of_its_items() -> None:
    """A `notfound` logs how many items it names, at debug, and not the items.

    Core logs one only under `-debug=net`; the items are the peer's to size,
    so a line carrying them is a line the peer sizes.
    """
    logged, debug = debug_recorder()
    warned, warning = log_recorder()
    node = a_handshake_node()
    node.download_manager = SimpleNamespace(received_not_found=lambda *_: None)
    node.logger.log_debug = debug
    node.logger.warning = warning
    peer = a_peer()
    items = [Inventory(InventoryType.MSG_TX, bytes([i]) * 32) for i in range(3)]
    not_found(node, NotFound(items).serialize(), peer)
    assert logged == [("net", "notfound of 3 items")]
    assert not warned
    assert not peer.stopped


def test_a_notfound_hands_the_items_to_the_download_manager() -> None:
    """Every item of a `notfound` is passed on, with the peer that sent it.

    `DownloadManager.received_not_found` is what picks the transaction
    items out and completes their announcements.
    """
    node = a_handshake_node()
    handed: list[Any] = []
    node.download_manager = SimpleNamespace(
        received_not_found=lambda conn_id, items: handed.append(
            (conn_id, [(item.type_code, item.hash) for item in items])
        )
    )
    items = [
        Inventory(InventoryType.MSG_WTX, b"\x11" * 32),
        Inventory(InventoryType.MSG_BLOCK, b"\x22" * 32),
    ]
    not_found(node, NotFound(items).serialize(), a_peer(id=5))
    assert handed == [(5, [(item.type_code, item.hash) for item in items])]


def test_a_notfound_with_octets_past_its_items_hands_them_on() -> None:
    """ISS 2097: Core's `NOTFOUND` reads the items, and nothing after them."""
    node = a_handshake_node()
    handed: list[Any] = []
    node.download_manager = SimpleNamespace(
        received_not_found=lambda conn_id, items: handed.append((conn_id, items))
    )
    item = Inventory(InventoryType.MSG_WTX, b"\x11" * 32)
    not_found(node, NotFound([item]).serialize() + b"\x00", a_peer(id=5))
    assert handed == [(5, (item,))]


def a_transaction() -> Tx:
    """Build a random transaction carrying a witness.

    With a witness, so that a txid and a wtxid are different bytes and
    an answer naming the wrong one cannot pass.
    """
    # with a witness, so that a txid and a wtxid are different bytes and
    # an answer naming the wrong one cannot pass
    transaction = generate_random_transaction()
    transaction.vin[0].script_witness = Witness([b"\x11" * 32])
    return transaction


def a_data_node(
    *,
    mempool: Mempool | None = None,
    block_index: Any = None,
    block_db: Any = None,
    status: NodeStatus = NodeStatus.BlockSynced,
    is_initial_block_download: bool = False,
) -> Any:
    """Build a node whose mempool, chain and download manager are real enough.

    Out of initial block download by default, since a transaction callback
    only accepts there; `is_initial_block_download` moves that to test the
    gate. `config.chain` is `node.chain` itself, as `Node.__init__` keeps
    them (`self.chain = config.chain`).
    """
    node = a_handshake_node(status=status)
    node.is_initial_block_download = is_initial_block_download
    node.mempool = mempool if mempool is not None else Mempool(Logger(debug=True))
    # a file that is not there: an estimator with no history
    node.fee_estimator = FeeEstimator(
        Path("/nonexistent/fee_estimates.dat"), Logger(debug=True)
    )
    node.config.chain = node.chain
    # `new_pow_valid_block`'s own high-water mark, Core's
    # `m_highest_fast_announce`, zero until a call moves it
    node.highest_fast_announce = 0
    # `main.new_pow_valid_block`'s last block, Core's `m_most_recent_block`
    node.most_recent_block = None
    # `getblocktxn`'s blocks read from the store
    node.blocktxn_blocks = {}
    node.block_db = block_db
    node.download_manager = DownloadManager(node, node.logger)
    # every (peer, txid, wtxid) `tx` completed an announcement for
    node.download_manager.tx_responses = []
    # every (peer, header) `headers` asked to direct-fetch towards
    node.download_manager.direct_fetches = []
    node.download_manager.received_tx_response = lambda conn_id, txid, wtxid: (
        node.download_manager.tx_responses.append((conn_id, txid, wtxid))
    )
    node.download_manager.headers_direct_fetch = lambda conn, last_header: (
        node.download_manager.direct_fetches.append((conn.id, last_header))
    )
    # written by `getdata` only where `advance_getdata` pauses; empty
    # here for every test that never sets `pause_send`
    node.pending_getdata = {}
    node.pending_cfilters = {}
    if block_index is not None:
        node.chainstate.block_index = block_index
    node.tx_checks = TxChecks()
    return node


def relay(node: Any, payload: bytes, peer: Any) -> None:
    """Run `tx`, then settle what it queued as though its scripts passed."""
    tx(node, payload, peer)
    settle_tx(node, node.tx_checks.unqueue(peer.id), None)


def test_a_transaction_that_verifies_is_kept_and_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transaction whose checks and scripts pass is kept and reported.

    Kept in the mempool, and reported to `download_manager.received_txs`
    keyed on the sending peer's id, for the download manager's own
    announce-to-others bookkeeping. Kept at the vsize verification
    answered (btclib-org/btclib-node#1357).
    """
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, 999, []),
    )
    transaction = a_transaction()
    node = a_data_node()
    peer = a_peer(id=3)
    relay(node, TxMsg(transaction, include_witness=True).serialize(), peer)
    assert node.mempool.contains_tx(transaction)
    assert node.mempool.vsizes[transaction.hash] == 999
    assert node.download_manager.received_txs == [(3, transaction.hash)]
    # a novel transaction the mempool took: what eviction reads (ISS 1064)
    assert peer.last_novel_tx_time > 0
    # Core's `TransactionAddedToMempool`, on a chain the double keeps current
    assert list(node.fee_estimator.mempool_txs) == [transaction.id]


@pytest.mark.parametrize(
    ("refusal", "held"),
    [
        (None, False),
        (MissingPrevoutError, False),
        (BTClibValueError, False),
        (None, True),
    ],
    ids=["accepted", "missing-parents", "refused", "already-held"],
)
def test_a_transaction_completes_the_senders_announcement_whatever_becomes_of_it(
    monkeypatch: pytest.MonkeyPatch, refusal: type[Exception] | None, *, held: bool
) -> None:
    """Core's `ReceivedTx` answers the sender's announcement before judging it.

    So the next peer to have announced the transaction is asked for it at
    once, instead of when the request times out, whether the sender's copy
    was kept or not, or was one the mempool already held. One that passes
    is queued for its script check with its announcement already completed.
    """

    def verify(node: Any, transaction: Any) -> MempoolCandidate:
        if refusal is not None:
            raise refusal
        return MempoolCandidate(0, 999, [])

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", verify)
    transaction = a_transaction()
    node = a_data_node()
    if held:
        node.mempool.add_tx(transaction)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert node.download_manager.tx_responses == [(3, transaction.id, transaction.hash)]
    assert (3 in node.tx_checks.queued) is (refusal is None and not held)


def test_a_transaction_with_octets_past_it_is_queued_without_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 2097: Core's `TX` reads the transaction, and nothing after it."""
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, 999, []),
    )
    transaction = a_transaction()
    node = a_data_node()
    payload = TxMsg(transaction, include_witness=True).serialize()
    tx(node, payload + b"\x00", a_peer(id=3))
    assert node.download_manager.tx_responses == [(3, transaction.id, transaction.hash)]
    assert 3 in node.tx_checks.queued


def test_a_transaction_from_a_block_relay_only_peer_completes_nothing() -> None:
    """A peer disconnected for sending one has no announcement to complete."""
    node = a_data_node()
    peer = a_peer(id=3, block_relay=True)
    tx(node, TxMsg(a_transaction(), include_witness=True).serialize(), peer)
    assert node.download_manager.tx_responses == []


def test_a_transaction_in_initial_block_download_completes_nothing() -> None:
    """Core drops it before `ReceivedTx`, with nothing asked for yet."""
    node = a_data_node(is_initial_block_download=True)
    tx(node, TxMsg(a_transaction(), include_witness=True).serialize(), a_peer(id=3))
    assert node.download_manager.tx_responses == []


def test_a_transaction_whose_parents_are_missing_is_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MissingPrevoutError` out of verification drops the transaction quietly.

    This node lacking the parent is not a reason to keep asking or to
    report anything: it is simply not kept.
    """

    def missing(node: Any, transaction: Any) -> NoReturn:
        raise MissingPrevoutError

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", missing)
    transaction = a_transaction()
    node = a_data_node()
    peer = a_peer(id=3)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), peer)
    assert not node.mempool.contains_tx(transaction)
    assert node.download_manager.received_txs == []
    assert peer.last_novel_tx_time == 0


def test_a_transaction_only_relay_policy_refuses_costs_the_peer_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`NonStandardTxError` out of verification drops the transaction alone.

    Core's own rule above the flag set `interpreter.STANDARD_FLAGS`
    copies: "we do not ban/disconnect nodes that forward txs violating
    the additional (non-mandatory) rules here, to improve forwards and
    backwards compatibility" (`src/policy/policy.h:112-117`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag). The class is no
    `MisbehavingError`, so even let out of `tx` it would leave the peer
    as it is: `p2p.main._drop`'s own `isinstance(e, MisbehavingError)`
    check discourages for nothing else --
    `test_a_message_that_does_not_parse_costs_the_peer_nothing`
    (`p2p/main_test.py`) is that half, by type. The catch this pins
    keeps it inside `tx`, which hands it to `_rejected` as a refusal of
    the transaction.
    """

    def non_standard(node: Any, transaction: Any) -> NoReturn:
        err_msg = "non-minimal push"
        raise NonStandardTxError(err_msg)

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", non_standard)
    transaction = a_transaction()
    node = a_data_node()
    # the class is on the sparing side of `_drop`, as the docstring says
    assert not issubclass(NonStandardTxError, MisbehavingError)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert not node.mempool.contains_tx(transaction)
    assert node.download_manager.received_txs == []


def test_a_transaction_failing_a_consensus_check_costs_the_peer_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare `BTClibValueError` out of verification drops the transaction.

    Unlike `NonStandardTxError` above, this is the consensus half: Core
    does not discourage a peer for *any* transaction failure -- "Tx
    failures never trigger disconnections/bans ... either due to
    non-consensus relay policies ... or due to new consensus rules
    introduced in soft forks" (`src/validation.cpp:2112-2117`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag) -- and there is no
    `MaybePunishNodeForTx` at all, where `MaybePunishNodeForBlock`
    exists and is called.
    `test_a_consensus_invalid_transaction_costs_the_peer_nothing`
    (`p2p/main_test.py`) is the same claim through `handle_p2p`'s own
    dispatch rather than by calling `tx` directly.
    btclib-org/btclib-node#843
    """

    def consensus_invalid(node: Any, transaction: Any) -> NoReturn:
        err_msg = "bad-txns-nonfinal"
        raise BTClibValueError(err_msg)

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", consensus_invalid)
    transaction = a_transaction()
    node = a_data_node()
    tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert not node.mempool.contains_tx(transaction)
    assert node.download_manager.received_txs == []


def test_a_refused_transaction_is_not_reverified_on_resubmission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second copy of a refused wtxid is dropped before verification reruns.

    `interpreter.check_transaction` pays for two full engine runs on the
    failing path (`_consensus_accepts`'s own second `verify_transaction`
    call), so a peer resending a candidate this node has already refused
    is what `Mempool.mark_rejected` bounds. btclib-org/btclib-node#845
    """
    calls: list[bytes] = []

    def consensus_invalid(node: Any, transaction: Any) -> NoReturn:
        calls.append(transaction.hash)
        err_msg = "bad-txns-nonfinal"
        raise BTClibValueError(err_msg)

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", consensus_invalid)
    transaction = a_transaction()
    node = a_data_node()
    payload = TxMsg(transaction, include_witness=True).serialize()
    tx(node, payload, a_peer(id=3))
    tx(node, payload, a_peer(id=4))
    assert calls == [transaction.hash]
    assert not node.mempool.contains_tx(transaction)


def test_a_held_txid_under_another_witness_is_refused_as_held(
    regtest_node: Callable[[], Node], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real verifier refuses a held txid as held, not as a conflict.

    Core's `PreChecks` answers "txn-same-nonwitness-data-in-mempool"
    ahead of its conflict checks; the held copy stays and the peer's
    is recorded as refused. btclib-org/btclib-node#1244
    """
    node, held, _ = a_node_holding(regtest_node, monkeypatch, 1_000)
    node.is_initial_block_download = False
    reasons: list[str] = []

    def recording(node: Node, transaction: Tx) -> MempoolCandidate:
        try:
            return pre_verify_mempool_acceptance(node, transaction)
        except TxRejectedError as exc:
            reasons.append(exc.reason)
            raise

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", recording)
    twin = a_twin(held)
    tx(node, TxMsg(twin, include_witness=True).serialize(), a_peer(id=3))
    assert reasons == ["txn-same-nonwitness-data-in-mempool"]
    assert node.mempool.was_recently_rejected(twin.hash)
    assert node.mempool.contains_tx(held)
    assert node.download_manager.received_txs == []


def test_a_dust_output_that_pays_a_fee_is_refused_and_not_relayed(
    regtest_node: Callable[[], Node],
) -> None:
    """A peer's spend with a dust output and a fee is recorded as refused.

    Core's `PreCheckEphemeralTx` (btclib-org/btclib-node#1594).
    """
    node = regtest_node()
    dusty = a_dusty_spend(node, 1_000)
    node.is_initial_block_download = False
    tx(node, TxMsg(dusty, include_witness=True).serialize(), a_peer(id=3))
    assert node.mempool.was_recently_rejected(dusty.hash)
    assert not node.mempool.contains_tx(dusty)


def test_a_fee_refusal_is_recorded_and_the_peer_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fee under the floor is a refusal like any other, recorded once.

    `TxRejectedError` is a `BTClibValueError`, so `tx` catches it rather
    than letting it reach `_drop`, and a resend is not verified again.
    btclib-org/btclib-node#1245
    """
    calls: list[bytes] = []

    def fee_refusal(node: Any, transaction: Any) -> NoReturn:
        calls.append(transaction.hash)
        reason, details = "min relay fee not met", "0 < 11"
        raise TxRejectedError(reason, details)

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", fee_refusal)
    transaction = a_transaction()
    node = a_data_node()
    payload = TxMsg(transaction, include_witness=True).serialize()
    tx(node, payload, a_peer(id=3))
    tx(node, payload, a_peer(id=4))
    assert calls == [transaction.hash]
    assert not node.mempool.contains_tx(transaction)


def test_a_transaction_missing_its_parent_is_reverified_on_resubmission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MissingPrevoutError` is not recorded, so a resend tries again.

    Unlike a genuine refusal: the missing parent can arrive on its own,
    with no block having to connect first, so nothing tells
    `Mempool`'s reject filter when a `MissingPrevoutError` might stop
    holding -- Core's identical exemption is `TX_MISSING_INPUTS`, never
    added to `m_recent_rejects` either.
    """
    calls: list[bytes] = []

    def missing(node: Any, transaction: Any) -> NoReturn:
        calls.append(transaction.hash)
        raise MissingPrevoutError

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", missing)
    transaction = a_transaction()
    node = a_data_node()
    payload = TxMsg(transaction, include_witness=True).serialize()
    tx(node, payload, a_peer(id=3))
    tx(node, payload, a_peer(id=4))
    assert calls == [transaction.hash, transaction.hash]


def test_a_transaction_already_held_skips_reverification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wtxid already in the mempool is dropped before verification runs.

    `test_a_transaction_already_held_is_not_reported_twice` below already
    covers the outcome; this is the same case for the cost, which
    `contains_tx`'s own pre-verification check in `tx` is what spares.
    """
    # a single-line lambda rather than a `def`: this is asserted never to
    # run, and a `def` whose body sits on its own line is a statement
    # coverage counts separately from the assignment that defines it, so
    # a call that never happens would leave that line permanently unmet
    # by the 100% floor rather than proving the point the test makes
    calls: list[bytes] = []
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, transaction: calls.append(transaction.hash),
    )
    transaction = a_transaction()
    node = a_data_node()
    node.mempool.add_tx(transaction)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert not calls


@pytest.mark.parametrize("site", ["confirmed", "rejects"])
def test_what_a_filter_finds_skips_verification(
    monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    """ISS 1851: Core's `ReceivedTx` drops what `AlreadyHaveTx` finds.

    Whether recently confirmed or refused: a transaction the filter
    holds, and one it finds without having held it, are not verified.
    """
    calls: list[bytes] = []
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, transaction: calls.append(transaction.hash),
    )
    node = a_data_node()
    held = a_transaction()
    bloom = a_small_filter(held.hash)
    if site == "confirmed":
        node.download_manager.recent_confirmed = bloom
    else:
        node.mempool._recent_rejects = bloom
    candidates = (a_transaction() for _ in range(2000))
    never = next(t for t in candidates if t.hash in bloom)
    for transaction in (held, never):
        tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert not calls


def test_a_corrupted_stored_record_propagates_out_of_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tx` has no catch of its own for `ChainstateInconsistencyError`.

    Unlike `MissingPrevoutError` above, it propagates uncaught, for
    `p2p.main._dispatch`'s own generic catch to log it and keep the
    peer, undiscouraged -- `test_a_callback_that_raises_keeps_the_peer`
    (`p2p/main_test.py`) already proves that half by type,
    `ChainstateInconsistencyError` being a plain `RuntimeError`.
    btclib-org/btclib-node#631
    """

    def corrupted(node: Any, transaction: Any) -> NoReturn:
        err_msg = (
            "Coin deserialization failure: not enough data for the output value: "
            "0 bytes instead of 8"
        )
        raise ChainstateInconsistencyError(err_msg)

    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", corrupted)
    transaction = a_transaction()
    node = a_data_node()
    with pytest.raises(ChainstateInconsistencyError):
        tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert not node.mempool.contains_tx(transaction)
    assert node.download_manager.received_txs == []


def test_a_transaction_received_in_initial_block_download_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transaction arriving in IBD is dropped, not the peer.

    #129: this node's version asks a full-relay peer for transactions
    whether or not it is syncing, so a transaction sent while this node
    is still syncing is possible -- Core's own reason for the same drop
    is that the utxo set is not caught up enough to check it, not that
    the peer misbehaved. pre_verify_mempool_acceptance is patched to
    accept unconditionally, so the mempool staying empty is the gate
    firing rather than a coincidental rejection.
    """
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, tx.vsize, []),
    )
    transaction = a_transaction()
    node = a_data_node(is_initial_block_download=True)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert not node.mempool.contains_tx(transaction)
    assert node.download_manager.received_txs == []


def test_a_transaction_already_held_is_not_reported_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transaction already in the mempool is not reported a second time.

    `contains_tx` gates the report ahead of `add_tx`, so a duplicate
    never reaches `download_manager.received_txs` even though
    `add_tx` itself would be a harmless no-op for it.
    """
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, tx.vsize, []),
    )
    transaction = a_transaction()
    node = a_data_node()
    node.mempool.add_tx(transaction)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert node.download_manager.received_txs == []


def test_a_transaction_a_full_mempool_declined_is_not_reported_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transaction the mempool evicts right back out is not reported either.

    add_tx adds this provisionally and evicts it right back out for
    being the only, and so the worst, transaction held once past
    bytesize_limit (Mempool._evict_to_limit, btclib-org/btclib-node#294)
    -- the same transaction the pre-call contains_tx check alone
    cannot see either way, since it answers False both before the call
    and after. Reporting it here would queue it for announcement to
    every other peer, and one that then asks for it gets `notfound`
    for a transaction this node never actually kept.
    btclib-org/btclib-node#277
    """
    # add_tx adds this provisionally and evicts it right back out for
    # being the only, and so the worst, transaction held once past
    # bytesize_limit (Mempool._evict_to_limit, btclib-org/btclib-node#294)
    # -- the same transaction the pre-call contains_tx check alone
    # cannot see either way, since it answers False both before the call
    # and after. Reporting it here would queue it for announcement to
    # every other peer, and one that then asks for it gets `notfound`
    # for a transaction this node never actually kept.
    # btclib-org/btclib-node#277
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, tx.vsize, []),
    )
    transaction = a_transaction()
    node = a_data_node()
    node.mempool.bytesize_limit = 0
    relay(node, TxMsg(transaction, include_witness=True).serialize(), a_peer(id=3))
    assert not node.mempool.contains_tx(transaction)
    assert node.download_manager.received_txs == []


def an_info(*, downloaded: bool, index: int = 0) -> SimpleNamespace:
    """Build a block info stand-in: `downloaded` and `index` as given, valid."""
    return SimpleNamespace(
        downloaded=downloaded, index=index, status=BlockStatus.valid_header
    )


class FakeBlockIndex:
    """A block index stand-in with fixed answers and recorded calls.

    `header_dict` is `infos` itself, the same way the real `BlockIndex`'s
    `get_block_info` reads `self.header_dict[block_hash]` -- a block
    hash this stand-in was built with is "known" on both counts at once,
    matching the real object rather than needing a second table kept in
    step with the first.
    """

    def __init__(
        self, infos: dict[bytes, Any], *, accepts_headers: bool = True
    ) -> None:
        """Answer `get_block_info`, record `marked` calls.

        No `invalidate`: a call to it raises, which is what the tests over
        this stand-in assert against.

        `accepts_headers` is what `add_headers` answers with for a
        header naming a hash `infos` does not already carry: `True`
        indexes it (`get_block_info` sees it from then on), `False`
        answers `None`, `BlockIndex.add_headers`'s own answer for a
        single header whose own parent this index does not know either
        -- btclib-org/btclib-node#711's own case.
        """
        self.infos = infos
        self.header_dict = infos
        self.marked: list[bytes] = []
        self.accepts_headers = accepts_headers
        self.added_headers: list[BlockHeader] = []
        # regtest's genesis alone is active, one unit of work, and always
        # indexed, as a real `BlockIndex` always has it: `contextual_check_
        # block`'s own parent lookup reads it for any block built here,
        # every one of them extending genesis directly
        genesis = RegTest().genesis.hash
        self.active_chain = [genesis]
        self.chainwork = {genesis: 1}
        self.infos.setdefault(
            genesis,
            SimpleNamespace(header=RegTest().genesis, index=0, downloaded=True),
        )

    def get_block_info(self, block_hash: bytes) -> Any:
        """Return the fixed info this block hash was constructed with."""
        return self.infos[block_hash]

    def set_downloaded(self, block_hash: bytes) -> None:
        """Record that this block hash was marked downloaded."""
        self.marked.append(block_hash)

    def add_headers(
        self, headers: list[BlockHeader], *, min_pow_checked: bool = True
    ) -> bytes | None:
        """Index the one header `block` ever calls this with, or refuse it.

        `BlockIndex.add_headers`'s own contract for a single header:
        the hash it just indexed, or `None` for a header this stand-in
        was built to refuse. `min_pow_checked` is recorded and not acted
        on: no block here reaches the threshold's refusal.
        """
        self.min_pow_checked = min_pow_checked
        self.added_headers.extend(headers)
        (header,) = headers
        if not self.accepts_headers:
            return None
        self.infos[header.hash] = an_info(downloaded=False, index=1)
        self.chainwork[header.hash] = 2
        return header.hash


def a_block() -> Block:
    """Build one valid block extending regtest's genesis."""
    (block,) = generate_random_chain(1, RegTest().genesis.hash)
    return block


@pytest.fixture
def activations(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record the node of each `activate_best_chain` call, and run none.

    For a test of what a block stores, over a stand-in index or store
    that `update_chain` cannot read. `cmpctblock_test.py` connects blocks
    on a real node.
    """
    calls: list[object] = []
    monkeypatch.setattr(cb, "activate_best_chain", calls.append)
    return calls


def test_a_block_that_was_asked_for_is_stored_and_marked_downloaded(
    activations: list[object],
) -> None:
    """A block matching a pending download-queue entry is stored and marked.

    Stored, it is no longer awaited from anybody: it leaves the queue of
    every peer it was asked of, which stop stalling. The best chain is
    activated once.
    """
    block = a_block()
    index = FakeBlockIndex({block.header.hash: an_info(downloaded=False, index=1)})
    added: list[Block] = []
    node = a_data_node(
        block_index=index, block_db=SimpleNamespace(add_block=added.append)
    )
    peer = a_peer(download_queue=[block.header.hash])
    other = a_peer(id=1, download_queue=[block.header.hash])
    other.block_availability.stalling_since = 5.0
    node.p2p_manager.connections = {0: peer, 1: other}
    block_callback(
        node,
        BlockMsg(block, include_witness=True, check_validity=False).serialize(
            check_validity=False
        ),
        peer,
    )
    assert peer.download_queue == []
    assert other.download_queue == []
    assert other.block_availability.stalling_since == 0.0
    # novel and stored: what eviction reads (ISS 1064)
    assert peer.last_novel_block_time > 0
    assert added == [block]
    assert index.marked == [block.header.hash]
    assert activations == [node]


@pytest.mark.usefixtures("activations")
@pytest.mark.parametrize("downloaded", [False, True])
def test_a_new_block_stored_is_offered_to_new_pow_valid_block(
    monkeypatch: pytest.MonkeyPatch,
    downloaded: bool,  # noqa: FBT001
) -> None:
    """ISS 1315: Core's `AcceptBlock` calls `NewPoWValidBlock` for a new block.

    One already held returns before it, as Core's `fAlreadyHave` does.
    """
    offered: list[Block] = []
    monkeypatch.setattr(cb, "new_pow_valid_block", lambda _, b: offered.append(b))
    block = a_block()
    index = FakeBlockIndex({block.header.hash: an_info(downloaded=downloaded, index=1)})
    node = a_data_node(block_index=index, block_db=SimpleNamespace(add_block=id))
    block_callback(
        node,
        BlockMsg(block, include_witness=True, check_validity=False).serialize(
            check_validity=False
        ),
        a_peer(download_queue=[block.header.hash]),
    )
    assert offered == ([] if downloaded else [block])


def test_a_block_already_stored_is_not_stored_again(
    activations: list[object],
) -> None:
    """A block already downloaded is not re-added, nor re-marked.

    Only the peer that sent it stops being asked for it. The best chain
    is still activated, as Core's `ProcessNewBlock` activates it.
    """
    block = a_block()
    index = FakeBlockIndex({block.header.hash: an_info(downloaded=True)})
    added: list[Block] = []
    node = a_data_node(
        block_index=index, block_db=SimpleNamespace(add_block=added.append)
    )
    peer = a_peer(download_queue=[block.header.hash])
    other = a_peer(id=1, download_queue=[block.header.hash])
    node.p2p_manager.connections = {0: peer, 1: other}
    block_callback(
        node,
        BlockMsg(block, include_witness=True, check_validity=False).serialize(
            check_validity=False
        ),
        peer,
    )
    assert not added
    assert index.marked == []
    assert peer.last_novel_block_time == 0
    assert peer.download_queue == []
    assert other.download_queue == [block.header.hash]
    assert activations == [node]


def a_block_claiming_an_easier_target_than_the_chain_allows(block: Block) -> Block:
    """Rebuild `block` with `bits` set past regtest's own proof-of-work limit.

    regtest's limit is 7fffff00..., and a target has 32 octets to fit
    in: 800000... is the next one up that still does.
    """
    # regtest's limit is 7fffff00..., and a target has 32 octets to fit
    # in: 800000... is the next one up that still does
    header = BlockHeader(
        version=block.header.version,
        previous_block_hash=block.header.previous_block_hash,
        merkle_root=block.header.merkle_root,
        time=block.header.time,
        bits=b"\x21\x00\x80\x00",
        nonce=block.header.nonce,
        check_validity=False,
    )
    return Block(header, block.transactions, check_validity=False)


def test_a_block_whose_proof_of_work_does_not_hold_up_is_refused() -> None:
    """A block failing proof of work is refused, not stored, nor invalidated.

    The raise still reaches main.handle_p2p, which drops the peer. Core's
    `CheckBlock` asks the proof of work, and a `CheckBlock` failure is never
    marked (`main.is_block_failed`).
    """
    added: list[Block] = []
    broken = a_block_claiming_an_easier_target_than_the_chain_allows(a_block())
    index = FakeBlockIndex({broken.header.hash: an_info(downloaded=False)})
    node = a_data_node(
        block_index=index, block_db=SimpleNamespace(add_block=added.append)
    )
    payload = BlockMsg(broken, include_witness=True, check_validity=False).serialize(
        check_validity=False
    )
    with pytest.raises(MisbehavingError):
        block_callback(node, payload, a_peer(download_queue=[broken.header.hash]))
    assert not added
    assert index.marked == []


@pytest.mark.usefixtures("activations")
def test_an_unsolicited_block_extending_a_known_parent_is_indexed_and_stored() -> None:
    """A block this node never separately indexed is not a `KeyError`.

    `a_block()` extends regtest's own genesis, so its own header's
    parent is known even though this test's own `FakeBlockIndex` starts
    with nothing in it -- the shape a block arrives in unannounced by a
    prior `headers` round, over `inv`/`getdata` alone, or the exact
    reproduction issue #711 itself carries: `block` calling
    `get_block_info` on a hash this stand-in has no entry for at all
    would raise `KeyError` and not `BTClibValueError` -- an exception
    `p2p.main._dispatch`'s own `except Exception` catches, but never
    discourages the peer for, `isinstance(e, MisbehavingError)` being
    `False` for it. This is the accepting half of #711; the refusing
    half is
    `test_an_unsolicited_block_with_an_unknown_parent_is_refused` below.
    """
    block = a_block()
    index = FakeBlockIndex({})
    added: list[Block] = []
    node = a_data_node(
        block_index=index, block_db=SimpleNamespace(add_block=added.append)
    )
    payload = BlockMsg(block, include_witness=True, check_validity=False).serialize(
        check_validity=False
    )
    block_callback(node, payload, a_peer())
    assert added == [block]
    assert index.marked == [block.header.hash]
    assert [header.hash for header in index.added_headers] == [block.header.hash]


def test_an_unsolicited_block_with_an_unknown_parent_is_refused() -> None:
    """A block naming a parent this node has never heard of is not a `KeyError`.

    Core's own `AcceptBlockHeader` (`validation.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag) refuses exactly this
    shape with `BLOCK_MISSING_PREV`, and `MaybePunishNodeForBlock`
    (`net_processing.cpp`, same sha) calls `Misbehaving` for it --
    `MisbehavingError` here is what `p2p.main._dispatch`'s own `except`
    answers by discouraging and dropping the peer
    (`test_a_callback_that_raises_a_btclib_exception_costs_the_peer`,
    `p2p/main_test.py`, covers that mechanics generically). A `KeyError`
    in its place is not discouraged. btclib-org/btclib-node#711
    """
    (orphan,) = generate_random_chain(1, b"\x11" * 32)
    index = FakeBlockIndex({}, accepts_headers=False)
    added: list[Block] = []
    node = a_data_node(
        block_index=index, block_db=SimpleNamespace(add_block=added.append)
    )
    payload = BlockMsg(orphan, include_witness=True, check_validity=False).serialize(
        check_validity=False
    )
    with pytest.raises(MisbehavingError):
        block_callback(node, payload, a_peer())
    assert not added
    assert index.marked == []
    assert orphan.header.hash not in index.infos


def test_a_block_with_an_unknown_parent_is_refused_without_the_parent() -> None:
    """The refusal names neither the parent the peer wrote nor a hash over it.

    The block's hash is taken over the parent field, so it is looked for
    too, in both byte orders.
    """
    (orphan,) = generate_random_chain(1, _KEY)
    node = a_data_node(block_index=FakeBlockIndex({}, accepts_headers=False))
    payload = BlockMsg(orphan, include_witness=True, check_validity=False).serialize(
        check_validity=False
    )
    with pytest.raises(MisbehavingError) as refusal:
        block_callback(node, payload, a_peer())
    block_hash = orphan.header.hash
    assert list(chained(refusal.value)) == [refusal.value]
    assert_secret_free(refusal.value, [_KEY, block_hash, block_hash[::-1]])
    assert str(refusal.value) == "prev-blk-not-found"


def a_block_payload(block: Block) -> bytes:
    """Serialize `block` as a `block` message, witnesses included."""
    return BlockMsg(block, include_witness=True, check_validity=False).serialize(
        check_validity=False
    )


def a_chainstate_node(tmp_path: Path, segwit_height: int = 0) -> Any:
    """Build a node over a real regtest `Chainstate`, its stored blocks listed.

    `segwit_height` stands in for the chain's own, the one consensus
    parameter `block` reads.
    """
    chainstate = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    added: list[Block] = []
    node = a_data_node(
        block_index=chainstate.block_index,
        block_db=SimpleNamespace(add_block=added.append),
    )
    node.chainstate = chainstate
    node.chain = SimpleNamespace(
        pow_limit_bits=RegTest().pow_limit_bits,
        consensus=replace(RegTest().consensus, segwit_height=segwit_height),
    )
    node.config.chain = node.chain
    node.added = added
    return node


def an_unrequested_block_node(tmp_path: Path, active: int) -> Any:
    """Build a node over a real regtest index, `active` blocks tall.

    What it stores is listed in `node.added`;
    `node.config.minimum_chain_work` is zero, regtest's own, until a
    test replaces it.
    """
    chainstate = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    block_index = chainstate.block_index
    headers = generate_random_header_chain(active, RegTest().genesis.hash)
    block_index.add_headers(headers)
    for header in headers:
        block_index.add_to_active_chain(header.hash)
    added: list[Block] = []
    node = a_data_node(
        block_index=block_index, block_db=SimpleNamespace(add_block=added.append)
    )
    node.chainstate = chainstate
    node.added = added
    return node


@pytest.mark.usefixtures("activations")
def test_a_body_its_header_does_not_commit_to_leaves_the_header_valid(
    tmp_path: Path,
) -> None:
    """ISS 1242: a mutated body is refused, and the honest one still stored.

    Core's `BLOCK` arm answers `IsBlockMutated` with `Misbehaving` and
    touches no index entry, so the block is asked of another peer.
    """
    node = a_chainstate_node(tmp_path)
    block_index = node.chainstate.block_index
    (honest,) = generate_random_chain(1, RegTest().genesis.hash)
    block_index.add_headers([honest.header])
    forged = Block(
        honest.header, [generate_coinbase(value=1, height=1)], check_validity=False
    )
    with pytest.raises(MisbehavingError, match="mutated block"):
        block_callback(node, a_block_payload(forged), a_peer())
    assert block_index.get_block_info(honest.header.hash).status != BlockStatus.invalid
    assert node.added == []
    block_callback(node, a_block_payload(honest), a_peer())
    assert node.added == [honest]
    assert block_index.get_block_info(honest.header.hash).downloaded
    assert block_index.get_block_info(honest.header.hash).status != BlockStatus.invalid
    node.chainstate.close()


def test_a_mutated_body_is_refused_before_its_header_is_indexed(
    tmp_path: Path,
) -> None:
    """ISS 1242: Core asks `IsBlockMutated` before `AcceptBlockHeader`."""
    node = a_chainstate_node(tmp_path)
    (honest,) = generate_random_chain(1, RegTest().genesis.hash)
    forged = Block(
        honest.header, [generate_coinbase(value=1, height=1)], check_validity=False
    )
    with pytest.raises(MisbehavingError, match="mutated block"):
        block_callback(node, a_block_payload(forged), a_peer())
    assert honest.header.hash not in node.chainstate.block_index.header_dict
    node.chainstate.close()


def test_a_mutated_block_is_refused_without_a_hash_over_its_merkle_root(
    tmp_path: Path,
) -> None:
    """The refusal is Core's text, with no hash of the block.

    No proof of work is asked before it, so the merkle root is the key's
    octets, and the block's hash over them is looked for too, in both byte
    orders.
    """
    node = a_chainstate_node(tmp_path)
    (honest,) = generate_random_chain(1, RegTest().genesis.hash)
    header = BlockHeader(
        version=honest.header.version,
        previous_block_hash=honest.header.previous_block_hash,
        merkle_root=_KEY,
        time=honest.header.time,
        bits=honest.header.bits,
        nonce=honest.header.nonce,
        check_validity=False,
    )
    forged = Block(header, honest.transactions, check_validity=False)
    with pytest.raises(MisbehavingError) as refusal:
        block_callback(node, a_block_payload(forged), a_peer())
    node.chainstate.close()
    assert list(chained(refusal.value)) == [refusal.value]
    assert_secret_free(refusal.value, [_KEY, header.hash, header.hash[::-1]])
    assert str(refusal.value) == "mutated block"


@pytest.mark.usefixtures("activations")
def test_a_mutated_body_of_a_downloaded_block_is_refused_all_the_same(
    tmp_path: Path,
) -> None:
    """ISS 1242: Core's `BLOCK` arm asks `IsBlockMutated` of every body.

    The block under that hash is stored already, which makes an honest
    body a no-op here; a body its header does not commit to still costs
    the peer, and leaves the stored block as it was.
    """
    node = a_chainstate_node(tmp_path)
    (honest,) = generate_random_chain(1, RegTest().genesis.hash)
    block_callback(node, a_block_payload(honest), a_peer())
    assert node.added == [honest]
    forged = Block(
        honest.header, [generate_coinbase(value=1, height=1)], check_validity=False
    )
    with pytest.raises(MisbehavingError, match="mutated block"):
        block_callback(node, a_block_payload(forged), a_peer())
    block_info = node.chainstate.block_index.get_block_info(honest.header.hash)
    assert block_info.downloaded
    assert block_info.status != BlockStatus.invalid
    assert node.added == [honest]
    node.chainstate.close()


@pytest.mark.parametrize("inbound", [True, False])
def test_a_block_whose_header_is_marked_invalid_is_refused_duplicate_invalid(
    tmp_path: Path,
    inbound: bool,  # noqa: FBT001
) -> None:
    """ISS 1344: Core's `BLOCK_CACHED_INVALID`, punished from an outbound peer.

    Measured against bitcoind: not stored, an inbound peer kept, an
    outbound one `Misbehaving`.
    """
    node = a_chainstate_node(tmp_path)
    block_index = node.chainstate.block_index
    (block,) = generate_random_chain(1, RegTest().genesis.hash)
    block_index.add_headers([block.header])
    block_index.invalidate(block.header.hash)
    with pytest.raises(BTClibValueError, match="duplicate-invalid") as refused:
        block_callback(node, a_block_payload(block), a_peer(inbound=inbound))
    assert isinstance(refused.value, MisbehavingError) is not inbound
    assert node.added == []
    assert not block_index.get_block_info(block.header.hash).downloaded
    node.chainstate.close()


@pytest.mark.usefixtures("activations")
def test_a_stored_block_marked_invalid_since_is_refused_duplicate_invalid(
    tmp_path: Path,
) -> None:
    """ISS 1344: Core's `AcceptBlockHeader` asks before `BLOCK_HAVE_DATA`."""
    node = a_chainstate_node(tmp_path)
    block_index = node.chainstate.block_index
    (block,) = generate_random_chain(1, RegTest().genesis.hash)
    block_callback(node, a_block_payload(block), a_peer())
    block_index.invalidate(block.header.hash)
    with pytest.raises(MisbehavingError, match="duplicate-invalid"):
        block_callback(node, a_block_payload(block), a_peer())
    assert node.added == [block]
    node.chainstate.close()


def test_a_body_failing_check_block_under_an_invalid_header_says_why(
    tmp_path: Path,
) -> None:
    """ISS 1344: Core's `CheckBlock` runs first, measured `bad-cb-multiple`."""
    node = a_chainstate_node(tmp_path)
    block_index = node.chainstate.block_index
    twice = generate_segwit_block(generate_coinbase(height=1))
    block_index.add_headers([twice.header])
    block_index.invalidate(twice.header.hash)
    with pytest.raises(MisbehavingError, match="more than one coinbase"):
        block_callback(node, a_block_payload(twice), a_peer(inbound=True))
    assert node.added == []
    node.chainstate.close()


def test_a_committed_body_failing_check_block_leaves_the_header_valid(
    tmp_path: Path,
) -> None:
    """ISS 1242: Core's `ProcessNewBlock` never marks a `CheckBlock` failure.

    Nor does it index the header, `CheckBlock` coming before `AcceptBlock`
    (ISS 1363), so the header is not there to be marked at all.
    """
    node = a_chainstate_node(tmp_path)
    twice = generate_segwit_block(generate_coinbase(height=1))
    with pytest.raises(MisbehavingError, match="more than one coinbase"):
        block_callback(node, a_block_payload(twice), a_peer())
    assert twice.header.hash not in node.chainstate.block_index.header_dict
    assert node.added == []
    node.chainstate.close()


@pytest.mark.usefixtures("activations")
@pytest.mark.parametrize("signet", [False, True])
def test_a_body_failing_its_signet_solution_leaves_no_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, signet: bool
) -> None:
    """ISS 2079: Core's `CheckBlock` asks the signet solution.

    `ProcessNewBlock` asks `CheckBlock` before `AcceptBlock` indexes the
    header (`src/validation.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag), so a body failing its solution leaves no header. `main.SigNet`
    is `RegTest` here: mining a block at signet's target takes millions of
    hashes. The same block, off signet, has its header indexed.
    """
    node = a_chainstate_node(tmp_path)
    node.chain = node.config.chain = RegTest()
    block = generate_segwit_block()
    header_dict = node.chainstate.block_index.header_dict
    if signet:
        monkeypatch.setattr("btclib_node.main.SigNet", RegTest)
        with pytest.raises(MisbehavingError, match="bad-signet-blksig"):
            block_callback(node, a_block_payload(block), a_peer())
        assert block.header.hash not in header_dict
    else:
        block_callback(node, a_block_payload(block), a_peer())
        assert block.header.hash in header_dict
    node.chainstate.close()


def test_check_block_failure_asks_assert_valid_block_not_plain_assert_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_refuse_before_indexing` asks `main.assert_valid_block`, isolated.

    So a signet block failing both its own BIP325 solution and
    `passes_check_block`'s other rules answers `bad-signet-blksig`
    first, matching `CheckSignetBlockSolution` running ahead of the
    merkle root in Core's own `CheckBlock` (`src/validation.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag) -- proven here, as
    `main_test.py`'s own isolated gating test is, by a stub standing in
    for `assert_valid_block` rather than a real block at signet's target,
    whose mining takes millions of hashes.
    """
    node = a_chainstate_node(tmp_path)
    twice = generate_segwit_block(generate_coinbase(height=1))

    def stub(*_args: object, **_kwargs: object) -> None:
        err_msg = "bad-signet-blksig: stub"
        raise MisbehavingError(err_msg)

    monkeypatch.setattr(cb, "assert_valid_block", stub)
    with pytest.raises(MisbehavingError, match="bad-signet-blksig"):
        cb._refuse_before_indexing(node, twice, a_peer())
    node.chainstate.close()


@pytest.mark.parametrize("inbound", [True, False])
def test_an_unrequested_low_work_block_failing_check_block_costs_its_peer(
    tmp_path: Path,
    inbound: bool,  # noqa: FBT001
) -> None:
    """ISS 1363: Core's `CheckBlock` runs before `AcceptBlock`'s early returns.

    Measured against bitcoind: an unrequested block at height 1 on a
    fork below a tip at height 2, carrying two coinbases, logs
    `Misbehaving` and disconnects the peer, the header left unindexed;
    the same block with one coinbase is taken quietly. From an inbound
    peer or an outbound one alike.
    """
    node = an_unrequested_block_node(tmp_path, 2)
    twice = a_block_at(node, 1, fork=0)
    twice = build_block(
        twice.header.previous_block_hash,
        [*twice.transactions, generate_coinbase(value=1, height=1)],
        1,
    )
    with pytest.raises(MisbehavingError, match="more than one coinbase"):
        deliver(node, twice, a_peer(inbound=inbound))
    assert twice.header.hash not in node.chainstate.block_index.header_dict
    assert node.added == []
    node.chainstate.close()


def test_a_committed_body_over_the_weight_invalidates_the_header(
    tmp_path: Path,
) -> None:
    """ISS 1242: Core's `bad-blk-weight` is contextual, and marks the block."""
    node = a_chainstate_node(tmp_path)
    over = generate_segwit_block(witness=bytes(MAX_BLOCK_WEIGHT))
    with pytest.raises(MisbehavingError, match="invalid weight"):
        block_callback(node, a_block_payload(over), a_peer())
    block_info = node.chainstate.block_index.get_block_info(over.header.hash)
    assert block_info.status == BlockStatus.invalid
    assert node.added == []
    node.chainstate.close()


@pytest.mark.parametrize("phrase", ["bad-txns-nonfinal", "bad-cb-height"])
def test_a_block_failing_a_contextual_consensus_rule_invalidates_the_header(
    tmp_path: Path, phrase: str
) -> None:
    """ISS 2075: Core's `AcceptBlock` marks such a block before storing it.

    `bad-txns-nonfinal` and `bad-cb-height` are `ContextualCheckBlock`'s
    `BLOCK_CONSENSUS`, which `InvalidBlockFound` marks and
    `MaybePunishNodeForBlock` punishes (`src/validation.cpp` and
    `src/net_processing.cpp`, at bitcoin/bitcoin@f0de87f040, the v32.1
    tag). The body is not mutated, so Core's `BLOCK` arm reaches them.
    """
    node = a_chainstate_node(tmp_path)
    nonfinal = phrase == "bad-txns-nonfinal"
    spend = locked_spend(
        generate_random_transaction(),
        1,
        lock_time=2_000_000_000 if nonfinal else 0,
        sequence=0,
    )
    coinbase = generate_coinbase(height=1 if nonfinal else 2)
    bad = build_block(RegTest().genesis.hash, [coinbase, spend], 0)
    with pytest.raises(MisbehavingError, match=f"^{phrase}$"):
        block_callback(node, a_block_payload(bad), a_peer())
    block_info = node.chainstate.block_index.get_block_info(bad.header.hash)
    assert block_info.status == BlockStatus.invalid
    assert node.added == []
    node.chainstate.close()


def test_a_compact_block_failing_a_contextual_consensus_rule_keeps_the_peer(
    tmp_path: Path,
) -> None:
    """ISS 2075: through BIP152 the header is marked and the peer kept.

    Core's `MaybePunishNodeForBlock` punishes no `BLOCK_CONSENSUS` block
    that came through `cmpctblock` (`net_processing.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag).
    """
    node = a_chainstate_node(tmp_path)
    bad = build_block(RegTest().genesis.hash, [generate_coinbase()], 0)
    node.chainstate.block_index.add_headers([bad.header])
    with pytest.raises(BTClibValueError, match=r"^bad-cb-height$") as refused:
        cb._accept_block(node, bad, a_peer(), requested=True, via_compact_block=True)
    assert not isinstance(refused.value, MisbehavingError)
    block_info = node.chainstate.block_index.get_block_info(bad.header.hash)
    assert block_info.status == BlockStatus.invalid
    assert node.added == []
    node.chainstate.close()


@pytest.mark.usefixtures("activations")
def test_a_block_whose_header_the_clock_has_since_fallen_behind_is_stored(
    tmp_path: Path,
) -> None:
    """A contextual refusal Core does not mark is left to `update_chain`.

    The header was indexed while the clock read a day later, so the block
    is `time-too-new` now, which Core does not ask again of a header it
    holds (`main.contextual_check_block`). The block is stored, its
    header left valid.
    """
    node = a_chainstate_node(tmp_path)
    later = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    block = build_block(
        RegTest().genesis.hash, [generate_coinbase(height=1)], 0, time=later
    )
    clock.set_mock_time(int(later.timestamp()))
    node.chainstate.block_index.add_headers([block.header])
    clock.set_mock_time(0)
    block_callback(node, a_block_payload(block), a_peer())
    assert node.added == [block]
    block_info = node.chainstate.block_index.get_block_info(block.header.hash)
    assert block_info.status != BlockStatus.invalid
    node.chainstate.close()


@pytest.mark.usefixtures("activations")
@pytest.mark.parametrize(("segwit_height", "stored"), [(1, True), (2, False)])
def test_a_witness_is_read_against_its_commitment_once_segwit_binds(
    tmp_path: Path,
    segwit_height: int,
    stored: bool,  # noqa: FBT001
) -> None:
    """ISS 1242: Core's `DeploymentActiveAfter` the parent, for SEGWIT.

    A block at height 1 carrying a witness it commits to: stored where
    segwit binds from height 1, a mutated body where it binds from 2.
    """
    node = a_chainstate_node(tmp_path, segwit_height)
    block = generate_segwit_block()
    if stored:
        block_callback(node, a_block_payload(block), a_peer())
        assert node.added == [block]
    else:
        with pytest.raises(MisbehavingError, match="mutated block"):
            block_callback(node, a_block_payload(block), a_peer())
        assert node.added == []
    node.chainstate.close()


def a_block_at(node: Any, height: int, *, fork: int | None = None) -> Block:
    """Build a block at `height`, above the tip or off the chain at `fork`.

    Headers from the tip, or the fork point, up to the parent are indexed,
    as a header sync would leave them.
    """
    block_index = node.chainstate.block_index
    base = len(block_index.active_chain) - 1 if fork is None else fork
    parent = block_index.active_chain[base]
    headers = generate_random_header_chain(
        height - 1 - base, parent, block_index.get_block_info(parent).header.time
    )
    block_index.add_headers(headers)
    tip = headers[-1].hash if headers else parent
    return build_block(tip, [generate_coinbase(height=height)], height)


def deliver(node: Any, block: Block, peer: Any = None) -> None:
    """Hand `block` to the `block` callback from `peer`, or a fresh one."""
    payload = BlockMsg(block, include_witness=True, check_validity=False).serialize(
        check_validity=False
    )
    block_callback(node, payload, peer if peer is not None else a_peer())


@pytest.mark.parametrize(
    ("ahead", "stored"), [(MIN_BLOCKS_TO_KEEP, True), (MIN_BLOCKS_TO_KEEP + 1, False)]
)
def test_an_unrequested_block_too_far_ahead_is_not_stored(
    tmp_path: Path,
    ahead: int,
    stored: bool,  # noqa: FBT001
) -> None:
    """ISS 1247: Core's `fTooFarAhead`, above the tip by more than 288."""
    node = an_unrequested_block_node(tmp_path, 1)
    block = a_block_at(node, 1 + ahead)
    deliver(node, block)
    assert (node.added == [block]) is stored
    downloaded = node.chainstate.block_index.get_block_info(
        block.header.hash
    ).downloaded
    assert downloaded is stored
    node.chainstate.close()


@pytest.mark.parametrize(("height", "stored"), [(2, True), (1, False)])
def test_an_unrequested_block_with_less_work_than_the_tip_is_not_stored(
    tmp_path: Path,
    height: int,
    stored: bool,  # noqa: FBT001
) -> None:
    """ISS 1247: Core's `fHasMoreOrSameWork`, the same work being enough."""
    node = an_unrequested_block_node(tmp_path, 2)
    block = a_block_at(node, height, fork=0)
    deliver(node, block)
    assert (node.added == [block]) is stored
    node.chainstate.close()


@pytest.mark.usefixtures("activations")
@pytest.mark.parametrize(("surplus", "stored"), [(0, True), (1, False)])
def test_an_unrequested_block_below_the_minimum_chain_work_is_not_stored(
    tmp_path: Path,
    surplus: int,
    stored: bool,  # noqa: FBT001
) -> None:
    """ISS 1247: Core's `MinimumChainWork`, the bound itself being enough."""
    node = an_unrequested_block_node(tmp_path, 1)
    block = a_block_at(node, 2)
    node.chainstate.block_index.add_headers([block.header])
    work = node.chainstate.block_index.chainwork[block.header.hash]
    node.config.minimum_chain_work = work + surplus
    deliver(node, block)
    assert (node.added == [block]) is stored
    node.chainstate.close()


@pytest.mark.parametrize("asked_of", ["this-peer", "another-peer"])
def test_a_block_asked_of_any_peer_is_stored_however_far_ahead(
    tmp_path: Path, asked_of: str
) -> None:
    """ISS 1247: Core's `IsBlockRequested`, whichever peer it was asked of."""
    node = an_unrequested_block_node(tmp_path, 1)
    block = a_block_at(node, MIN_BLOCKS_TO_KEEP + 10)
    # a distinct id from `deliver`'s own fresh peer below (`a_peer()`,
    # id 0 by default), as a real connection's would be
    asked = a_peer(id=1, download_queue=[block.header.hash])
    if asked_of == "this-peer":
        deliver(node, block, asked)
    else:
        node.p2p_manager.connections = {asked.id: asked}
        deliver(node, block)
        # stored, so no longer awaited from anybody: Core's `ProcessBlock`
        # calls `RemoveBlockRequest(hash, std::nullopt)`, clearing every
        # peer's own queue and not only the one it arrived from
        assert asked.download_queue == []
    assert node.added == [block]
    node.chainstate.close()


def block_inv(*hashes: bytes) -> bytes:
    """Serialize an `inv` announcing `hashes` as blocks."""
    return Inv([Inventory(InventoryType.MSG_BLOCK, h) for h in hashes]).serialize()


# the best header of `an_inv_index`, and the one header it holds
_HELD = b"\x33" * 32


def an_inv_index() -> Any:
    """Build a block index holding the one header `_HELD`, its best."""
    return SimpleNamespace(
        header_dict={_HELD: None},
        chainwork={_HELD: 1},
        get_block_locator_hashes=lambda: [_HELD],
    )


def test_a_transaction_is_taken_in_out_of_ibd_below_block_synced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1157: Core gates a `tx` and a tx `inv` on IBD, not on a sync stage.

    A node out of IBD whose status never reached `BlockSynced` -- fed its
    blocks by `submitblock`, say -- keeps the transaction and queues the
    announcement.
    """
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, tx.vsize, []),
    )
    transaction, announced = a_transaction(), a_transaction()
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    peer = a_peer(id=3, wtxidrelay_received=True)
    relay(node, TxMsg(transaction, include_witness=True).serialize(), peer)
    assert node.mempool.contains_tx(transaction)
    items = [Inventory(InventoryType.MSG_WTX, announced.hash)]
    inv(node, Inv(items).serialize(), peer)
    assert node.download_manager.inv_txs == [(3, announced.hash, False)]


def test_a_transaction_announced_in_initial_block_download_is_ignored() -> None:
    """A `wtx` `inv` in IBD is not queued, as Core adds no announcement."""
    node = a_data_node(is_initial_block_download=True)
    peer = a_peer(id=4, wtxidrelay_received=True)
    items = [Inventory(InventoryType.MSG_WTX, a_transaction().hash)]
    inv(node, Inv(items).serialize(), peer)
    assert node.download_manager.inv_txs == []
    assert not peer.sent


def test_a_block_announced_is_answered_with_a_getheaders() -> None:
    """An `inv` naming unknown blocks gets a `getheaders` from the best header.

    With no stop hash, as Core's `MaybeSendGetHeaders` sends it: the headers
    past the best one are what is asked for, not only up to the announced one.
    """
    node = a_data_node(block_index=an_inv_index())
    peer = a_peer()
    node.download_manager.headers_sync_timeouts[peer.id] = math.inf
    inv(node, block_inv(b"\x11" * 32, b"\x22" * 32), peer)
    (answer,) = peer.sent
    assert isinstance(answer, GetHeaders)
    assert answer.hash_stop == b"\x00" * 32
    assert answer.locator == (_HELD,)
    # Core's `CBlockLocator::DUMMY_VERSION`, not its `PROTOCOL_VERSION`
    assert answer.version == 70016


def test_a_block_announced_with_octets_past_the_items_is_answered() -> None:
    """ISS 2097: Core's `INV` reads the items, and nothing after them."""
    node = a_data_node(block_index=an_inv_index())
    peer = a_peer()
    node.download_manager.headers_sync_timeouts[peer.id] = math.inf
    inv(node, block_inv(b"\x11" * 32) + b"\x00", peer)
    (answer,) = peer.sent
    assert isinstance(answer, GetHeaders)


def test_a_block_this_node_has_a_header_for_asks_for_nothing() -> None:
    """An `inv` naming only blocks whose header is held asks for nothing."""
    node = a_data_node(block_index=an_inv_index())
    peer = a_peer()
    node.download_manager.headers_sync_timeouts[peer.id] = math.inf
    inv(node, block_inv(_HELD), peer)
    assert not peer.sent


def test_a_peer_syncing_headers_is_asked_on_every_block_announced() -> None:
    """A peer `sync_headers` already asked is asked on every block it announces.

    Neither once per peer nor once per block: here the peer has had its
    `inv`-triggered `getheaders` already, and another peer has brought in
    the same block. Each `getheaders` is answered before the next block.
    """
    node = a_data_node(status=NodeStatus.SyncingHeaders, block_index=an_inv_index())
    peer = a_peer()
    manager = node.download_manager
    manager.headers_sync_timeouts[peer.id] = math.inf
    manager.inv_triggered_getheaders.add(peer.id)
    manager.last_block_inv_triggering_headers_sync = b"\x11" * 32
    inv(node, block_inv(b"\x11" * 32), peer)
    headers(node, Headers([]).serialize(), peer)
    inv(node, block_inv(b"\x22" * 32), peer)
    assert len(peer.sent) == 2
    # a peer already syncing brings no block in
    assert manager.last_block_inv_triggering_headers_sync == b"\x11" * 32


def test_a_block_announced_before_the_sync_widens_it_by_one_peer() -> None:
    """Before `BlockSynced`, a new block adds its sender to the header sync.

    Core's `m_inv_triggered_getheaders_before_sync` and
    `m_last_block_inv_triggering_headers_sync`: a peer not yet asked for
    headers is asked once, and one block brings in one peer only.
    """
    node = a_data_node(status=NodeStatus.SyncingHeaders, block_index=an_inv_index())
    first, second = a_peer(id=1), a_peer(id=2)
    inv(node, block_inv(b"\x11" * 32), first)
    (answer,) = first.sent
    assert isinstance(answer, GetHeaders)
    # the same block from a second peer: that block has already brought
    # one peer in
    inv(node, block_inv(b"\x11" * 32), second)
    assert not second.sent
    # a new block from the first peer: that peer has had its one
    inv(node, block_inv(b"\x22" * 32), first)
    assert len(first.sent) == 1
    # the new block from the second peer brings it in
    inv(node, block_inv(b"\x22" * 32), second)
    assert len(second.sent) == 1
    assert node.download_manager.inv_triggered_getheaders == {1, 2}


def test_a_block_announced_while_a_getheaders_is_in_flight_asks_nothing() -> None:
    """Core's `MaybeSendGetHeaders`: one `getheaders` in flight per peer.

    The sync's own request unanswered, a block announced asks nothing more,
    so it cannot start a second stream of batches from the same peer.
    """
    node = a_data_node(status=NodeStatus.SyncingHeaders, block_index=an_inv_index())
    peer = a_peer()
    node.download_manager.headers_sync_timeouts[peer.id] = math.inf
    inv(node, block_inv(b"\x11" * 32), peer)
    inv(node, block_inv(b"\x22" * 32), peer)
    assert len(peer.sent) == 1


@pytest.mark.parametrize(
    ("elapsed", "sent"),
    [
        pytest.param(119, False, id="119s"),
        pytest.param(120, False, id="120s-exactly"),
        pytest.param(121, True, id="121s"),
    ],
)
def test_a_getheaders_unanswered_for_longer_than_two_minutes_is_sent_again(
    monkeypatch: pytest.MonkeyPatch, elapsed: int, *, sent: bool
) -> None:
    """Core's `HEADERS_RESPONSE_TIME`, strictly: two minutes, then another."""
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    node = a_data_node(status=NodeStatus.SyncingHeaders, block_index=an_inv_index())
    peer = a_peer()
    manager = node.download_manager
    manager.headers_sync_timeouts[peer.id] = math.inf
    manager.last_getheaders_timestamps[peer.id] = now - elapsed
    inv(node, block_inv(b"\x11" * 32), peer)
    assert bool(peer.sent) is sent
    assert manager.last_getheaders_timestamps[peer.id] == (
        now if sent else now - elapsed
    )


def test_a_block_announced_while_in_flight_still_spends_the_peer_s_turn() -> None:
    """Before the sync, a request dropped as in flight still counts, as in Core.

    `m_inv_triggered_getheaders_before_sync` and
    `m_last_block_inv_triggering_headers_sync` are set whether or not
    `MaybeSendGetHeaders` sent.
    """
    node = a_data_node(status=NodeStatus.SyncingHeaders, block_index=an_inv_index())
    peer = a_peer()
    manager = node.download_manager
    manager.last_getheaders_timestamps[peer.id] = time.time()
    inv(node, block_inv(b"\x11" * 32), peer)
    assert not peer.sent
    assert manager.inv_triggered_getheaders == {peer.id}
    assert manager.last_block_inv_triggering_headers_sync == b"\x11" * 32


def test_a_transaction_announced_that_we_lack_is_wanted() -> None:
    """A `wtx` `inv` for a transaction not held is queued to be asked for.

    Queued onto `download_manager.inv_txs` keyed by the announcing peer's id,
    and no answer sent directly -- the download manager decides who to ask.
    """
    transaction = a_transaction()
    node = a_data_node()
    peer = a_peer(id=4, wtxidrelay_received=True)
    items = [Inventory(InventoryType.MSG_WTX, transaction.hash)]
    inv(node, Inv(items).serialize(), peer)
    assert node.download_manager.inv_txs == [(4, transaction.hash, False)]
    assert not peer.sent


@pytest.mark.parametrize("by_wtxid", [True, False])
def test_a_transaction_inv_is_read_in_the_peer_s_own_relay_mode(
    by_wtxid: bool,  # noqa: FBT001
) -> None:
    """ISS 1183: Core ignores an `inv` that does not match `wtxidrelay`.

    A wtxid-relay peer's `MSG_TX` and another peer's `MSG_WTX` are both
    skipped; what is kept is queued under the hash it was announced by.
    """
    transaction = a_transaction()
    node = a_data_node()
    peer = a_peer(id=4, wtxidrelay_received=by_wtxid)
    items = [
        Inventory(InventoryType.MSG_WTX, transaction.hash),
        Inventory(InventoryType.MSG_TX, transaction.id),
    ]
    inv(node, Inv(items).serialize(), peer)
    kept = transaction.hash if by_wtxid else transaction.id
    assert node.download_manager.inv_txs == [(4, kept, not by_wtxid)]


_A, _B = a_hash(1), a_hash(2)
_TX, _WTX, _WITNESS_TX = (
    InventoryType.MSG_TX,
    InventoryType.MSG_WTX,
    InventoryType.MSG_WITNESS_TX,
)


@pytest.mark.parametrize(
    ("by_wtxid", "kinds", "queued"),
    [
        (
            False,
            [(_WTX, _A), (_TX, _A), (_TX, _B), (_TX, _A), (_TX, _B)],
            [(_A, True), (_B, True)],
        ),
        (
            True,
            [(_TX, _A), (_WTX, _A), (_WTX, _B), (_WTX, _A), (_WTX, _B)],
            [(_A, False), (_B, False)],
        ),
        (False, [(_TX, _A), (_TX, _B), (_TX, _A)], [(_A, True), (_B, True)]),
        (False, [(_TX, _A), (_WITNESS_TX, _A)], [(_A, True)]),
        (False, [(_WITNESS_TX, _A), (_TX, _A)], [(_A, True)]),
        (True, [(_WITNESS_TX, _A), (_WTX, _A)], [(_A, True), (_A, False)]),
        (True, [(_WTX, _A), (_WITNESS_TX, _A)], [(_A, False), (_A, True)]),
    ],
)
def test_a_transaction_inv_queues_each_hash_once(
    *,
    by_wtxid: bool,
    kinds: list[tuple[InventoryType, bytes]],
    queued: list[tuple[bytes, bool]],
) -> None:
    """Core takes the first item of each hash and kind in one `inv`.

    `MSG_TX` and `MSG_WITNESS_TX` are one kind, the txids, and `MSG_WTX`
    the other. A skipped item counts for neither, and the next `inv` starts
    afresh (`test_duplicate_tx_inv` in `test/functional/p2p_tx_download.py`,
    at bitcoin/bitcoin@f0de87f040, the v32.1 tag).
    """
    node = a_data_node()
    peer = a_peer(id=4, wtxidrelay_received=by_wtxid)
    message = Inv([Inventory(kind, h) for kind, h in kinds]).serialize()
    inv(node, message, peer)
    inv(node, message, peer)
    expected = [(4, h, txid) for h, txid in queued]
    assert node.download_manager.inv_txs == expected * 2


@pytest.mark.parametrize(
    ("kinds", "services"),
    [
        ((InventoryType.MSG_WITNESS_TX,), ServiceFlags.NODE_WITNESS),
        (
            (InventoryType.MSG_TX, InventoryType.MSG_WITNESS_TX),
            ServiceFlags.NODE_WITNESS,
        ),
        ((InventoryType.MSG_WITNESS_TX,), ServiceFlags.NODE_NONE),
    ],
)
def test_a_witness_tx_inv_is_a_txid_announcement_without_wtxidrelay(
    kinds: tuple[InventoryType, ...], services: ServiceFlags
) -> None:
    """ISS 1772: Core reads `MSG_WITNESS_TX` as a txid announcement.

    From a peer that did not send `wtxidrelay` it leads to one `getdata` for
    the txid, once even where `MSG_TX` names it too. The `getdata` is by
    `MSG_WITNESS_TX` where the peer offers `NODE_WITNESS`, else by `MSG_TX`.
    """
    peer = a_conn(
        1,
        inbound=False,
        wtxidrelay_received=False,
        version_message=a_services_version(services | ServiceFlags.NODE_NETWORK),
    )
    manager = make_manager([peer])
    txid = a_hash(7)
    items = [Inventory(kind, txid) for kind in kinds]
    inv(manager.node, Inv(items).serialize(), peer)
    manager.tx_download()
    fetch = (
        InventoryType.MSG_WITNESS_TX
        if services & ServiceFlags.NODE_WITNESS
        else InventoryType.MSG_TX
    )
    (asked_for,) = only(peer, GetData)
    assert asked_for.items == (Inventory(fetch, txid),)


@pytest.mark.parametrize("held", [False, True])
def test_a_witness_tx_inv_from_a_wtxid_relay_peer_is_a_txid_announcement(
    *, held: bool
) -> None:
    """ISS 1774: Core reads `MSG_WITNESS_TX` as a txid from a wtxid-relay peer.

    It is queued as a txid, and not queued where the mempool holds that txid.
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    if held:
        mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    peer = a_peer(id=4, wtxidrelay_received=True)
    items = [Inventory(InventoryType.MSG_WITNESS_TX, transaction.id)]
    inv(node, Inv(items).serialize(), peer)
    expected = [] if held else [(4, transaction.id, True)]
    assert node.download_manager.inv_txs == expected


@pytest.mark.parametrize("by_wtxid", [True, False])
def test_a_transaction_announced_that_we_hold_is_not_wanted(
    by_wtxid: bool,  # noqa: FBT001
) -> None:
    """An `inv` for a transaction already in the mempool is not queued.

    Looked up by wtxid for a wtxid-relay peer and by txid for another
    (ISS 1183), each announcing in its own mode.
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    if by_wtxid:
        item = Inventory(InventoryType.MSG_WTX, transaction.hash)
    else:
        item = Inventory(InventoryType.MSG_TX, transaction.id)
    peer = a_peer(id=4, wtxidrelay_received=by_wtxid)
    inv(node, Inv([item]).serialize(), peer)
    assert node.download_manager.inv_txs == []


def test_a_getdata_with_octets_past_its_items_is_served() -> None:
    """ISS 2097: Core's `GETDATA` reads the items, and nothing after them."""
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    peer = a_peer(last_inv_sequence=mempool.sequence)
    item = Inventory(InventoryType.MSG_WTX, transaction.hash)
    getdata(node, GetData([item]).serialize() + b"\x00", peer)
    (answer,) = peer.sent
    assert isinstance(answer, TxMsg)
    assert answer.tx == transaction


def test_a_transaction_this_node_holds_is_served() -> None:
    """A `getdata` for a held transaction is served, witness included as asked.

    Which identifier the peer asked by, and whether the answer carries the
    witness, are two different questions and the codes answer both.
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    # which identifier the peer asked by, and whether the answer carries
    # the witness, are two different questions and the codes answer both
    for type_code, identifier, with_witness in (
        (InventoryType.MSG_TX, transaction.id, False),
        (InventoryType.MSG_WITNESS_TX, transaction.id, True),
        (InventoryType.MSG_WTX, transaction.hash, True),
    ):
        peer = a_peer(last_inv_sequence=mempool.sequence)
        getdata(node, GetData([Inventory(type_code, identifier)]).serialize(), peer)
        (answer,) = peer.sent
        assert isinstance(answer, TxMsg)
        assert answer.tx == transaction
        assert answer.include_witness is with_witness


def test_serving_a_getdata_for_a_transaction_clears_it_unbroadcast() -> None:
    """A peer's `getdata` is the acknowledgment `unbroadcastcount` waits for.

    `Mempool.mark_broadcast`, Core's own `RemoveUnbroadcastTx` call site
    in `net_processing.cpp` -- by txid, the way `AddUnbroadcastTx` marked
    it, not by whichever identifier this particular peer asked by.
    btclib-org/btclib-node#1421
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    mempool.mark_broadcast_locally(transaction.id)
    assert mempool.unbroadcast == {transaction.id}
    node = a_data_node(mempool=mempool)
    peer = a_peer(last_inv_sequence=mempool.sequence)
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_WTX, transaction.hash)]).serialize(),
        peer,
    )
    assert mempool.unbroadcast == set()


def test_a_transaction_is_not_found_under_the_other_identifier() -> None:
    """A `getdata` naming the wrong identifier for a held tx gets `notfound`.

    `MSG_TX` by wtxid, and `MSG_WTX` by txid: the mempool is indexed on the
    identifier each type actually names, not on either interchangeably.
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    for type_code, identifier in (
        (InventoryType.MSG_TX, transaction.hash),
        (InventoryType.MSG_WTX, transaction.id),
    ):
        peer = a_peer(last_inv_sequence=mempool.sequence)
        item = Inventory(type_code, identifier)
        getdata(node, GetData([item]).serialize(), peer)
        (answer,) = peer.sent
        assert isinstance(answer, NotFound)
        assert answer.items == (item,)


def test_a_transaction_this_node_does_not_hold_gets_a_notfound() -> None:
    """A `getdata` for a transaction this node never held gets `notfound`.

    Core's own answer to a `getdata` `FindTxForGetData` cannot serve:
    `vNotFound` in `ProcessGetData`, src/net_processing.cpp.
    """
    # Core's own answer to a `getdata` `FindTxForGetData` cannot serve:
    # `vNotFound` in `ProcessGetData`, src/net_processing.cpp
    node = a_data_node()
    peer = a_peer()
    item = Inventory(InventoryType.MSG_TX, b"\x11" * 32)
    getdata(node, GetData([item]).serialize(), peer)
    (answer,) = peer.sent
    assert isinstance(answer, NotFound)
    assert answer.items == (item,)


def test_a_transaction_not_below_the_peer_s_sequence_gets_a_notfound() -> None:
    """ISS 2157: one whose entry sequence is not below the peer's is not served.

    Core's `FindTxForGetData` asks `info_for_relay` with the peer's
    `m_last_inv_sequence`. The peer here had a trickle with something
    queued after `earlier` entered and before `later` did.
    """
    earlier, later = a_transaction(), a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(earlier)
    peer = a_peer(last_inv_sequence=mempool.sequence)
    mempool.add_tx(later)
    node = a_data_node(mempool=mempool)
    items = [Inventory(InventoryType.MSG_WTX, tx.hash) for tx in (earlier, later)]
    getdata(node, GetData(items).serialize(), peer)
    tx_answer, notfound_answer = peer.sent
    assert isinstance(tx_answer, TxMsg)
    assert tx_answer.tx == earlier
    assert isinstance(notfound_answer, NotFound)
    assert notfound_answer.items == (items[1],)


def test_a_transaction_a_reorg_re_added_is_served_unannounced() -> None:
    """Its entry sequence is 0, as Core sets it under `bypass_limits`."""
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction, bypass_limits=True)
    node = a_data_node(mempool=mempool)
    peer = a_peer()
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_WTX, transaction.hash)]).serialize(),
        peer,
    )
    (answer,) = peer.sent
    assert isinstance(answer, TxMsg)
    assert answer.tx == transaction


def test_several_misses_batch_into_one_notfound_alongside_the_hits() -> None:
    """One `getdata` naming a hit and misses answers both, misses batched.

    The held transaction is sent directly and the misses collect into a single
    `notfound`, rather than one `notfound` per missing item.
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    peer = a_peer(last_inv_sequence=mempool.sequence)
    held = Inventory(InventoryType.MSG_WTX, transaction.hash)
    missing = [
        Inventory(InventoryType.MSG_TX, b"\x11" * 32),
        Inventory(InventoryType.MSG_WTX, b"\x22" * 32),
    ]
    getdata(node, GetData([held, *missing]).serialize(), peer)
    tx_answer, notfound_answer = peer.sent
    assert isinstance(tx_answer, TxMsg)
    assert tx_answer.tx == transaction
    assert isinstance(notfound_answer, NotFound)
    assert notfound_answer.items == tuple(missing)


def test_a_peer_that_declined_relay_is_not_served_a_transaction_it_asks_for() -> None:
    """A peer with `relay_tx` false gets no answer to a `getdata` for a tx.

    Every code it could ask by, because gating one of the three is a peer that
    gets the same answer by asking a different way -- not even `notfound`,
    matching Core's own silence on this path.
    """
    # every code it could ask by, because gating one of the three is a
    # peer that gets the same answer by asking a different way
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    for type_code, identifier in (
        (InventoryType.MSG_TX, transaction.id),
        (InventoryType.MSG_WITNESS_TX, transaction.id),
        (InventoryType.MSG_WTX, transaction.hash),
    ):
        peer = a_peer(relay_tx=False)
        getdata(node, GetData([Inventory(type_code, identifier)]).serialize(), peer)
        assert not peer.sent


def test_a_peer_that_declined_relay_is_still_served_a_block() -> None:
    """A peer with `relay_tx` false still gets a block it asked for, but no tx.

    One getdata carrying both kinds, so the assertion is that the
    answer is the block and nothing beside it: relay declined only
    gates transactions, never blocks.
    """
    # one getdata carrying both kinds, so the assertion is that the
    # answer is the block and nothing beside it
    block = a_block()
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(
        mempool=mempool,
        block_index=a_tall_block_index(0, block.header.hash),
        block_db=a_block_store(block),
    )
    peer = a_peer(relay_tx=False)
    items = [
        Inventory(InventoryType.MSG_WTX, transaction.hash),
        Inventory(InventoryType.MSG_BLOCK, block.header.hash),
    ]
    getdata(node, GetData(items).serialize(), peer)
    assert peer.sent == [a_wire_block(block, include_witness=False)]


def a_wire_block(block: Block, *, include_witness: bool) -> RawBlock:
    """Build the `block` message a `getdata` for `block` is answered with."""
    return RawBlock(
        block.serialize(include_witness=include_witness, check_validity=False)
    )


def test_a_block_this_node_holds_is_served() -> None:
    """A `getdata` for a held block is served, witness included when asked.

    The block carries witnesses, so that the two answers differ.
    """
    block = a_block_with_transactions(2)
    assert block.serialize(
        include_witness=True, check_validity=False
    ) != block.serialize(include_witness=False, check_validity=False)
    node = a_data_node(
        block_index=a_tall_block_index(0, block.header.hash),
        block_db=a_block_store(block),
    )
    for type_code, with_witness in (
        (InventoryType.MSG_BLOCK, False),
        (InventoryType.MSG_WITNESS_BLOCK, True),
    ):
        peer = a_peer()
        items = [Inventory(type_code, block.header.hash)]
        getdata(node, GetData(items).serialize(), peer)
        assert peer.sent == [a_wire_block(block, include_witness=with_witness)]


def test_a_block_this_node_does_not_hold_is_not_answered() -> None:
    """A `getdata` for a block indexed and not held gets silence, as in Core."""
    node = a_data_node(
        block_index=a_tall_block_index(0, b"\x11" * 32),
        block_db=a_block_store(None),
    )
    peer = a_peer()
    items = [Inventory(InventoryType.MSG_BLOCK, b"\x11" * 32)]
    getdata(node, GetData(items).serialize(), peer)
    assert not peer.sent


@pytest.mark.parametrize(
    "type_code",
    [
        InventoryType.MSG_BLOCK,
        InventoryType.MSG_WITNESS_BLOCK,
        InventoryType.MSG_CMPCT_BLOCK,
    ],
)
def test_a_stored_block_that_does_not_parse_is_not_served(
    type_code: InventoryType,
) -> None:
    """A corrupted record sends nothing and drops the peer.

    For every way of asking for the block. Its header is the block's own,
    so that it is the body that fails.
    """
    block = a_block_with_transactions(2)
    raw = block.serialize(check_validity=False)[:-1]
    store = a_block_store(block)
    store.get_raw_block = lambda h: raw
    block_index = a_recent_block_index(5)
    wanted = held_at(block_index, 4, block)
    node = a_data_node(block_index=block_index, block_db=store)
    peer = a_peer()
    getdata(node, GetData([Inventory(type_code, wanted)]).serialize(), peer)
    assert not peer.sent
    assert peer.stopped == [True]


def a_refused_getdata(node: Any, item: Inventory) -> list[str]:
    """Send `getdata` for `item`, check it is refused; return the errors logged.

    Refused as Core refuses a block it cannot read: nothing sent, the peer
    dropped.
    """
    errors, error = log_recorder()
    node.logger.error = error
    peer = a_peer()
    getdata(node, GetData([item]).serialize(), peer)
    assert not peer.sent
    assert peer.stopped == [True]
    return errors


@pytest.mark.parametrize(
    ("type_code", "depth"),
    [
        (InventoryType.MSG_BLOCK, 0),
        (InventoryType.MSG_CMPCT_BLOCK, 0),
        (InventoryType.MSG_CMPCT_BLOCK, MAX_CMPCTBLOCK_DEPTH + 1),
    ],
    ids=["block", "cmpct-block", "cmpct-block-past-depth"],
)
def test_a_record_holding_another_block_is_refused(
    *, type_code: InventoryType, depth: int
) -> None:
    """ISS 1990: a stored block whose header hashes to another hash is refused.

    Core reads these items with `ReadBlock(..., inv.hash)`.
    """
    length = MAX_CMPCTBLOCK_DEPTH + 10
    block_index = a_recent_block_index(length)
    asked, stored = a_block(), a_block_with_transactions(2)
    assert asked.header.hash != stored.header.hash
    wanted = held_at(block_index, length - 1 - depth, asked)
    node = a_data_node(block_index=block_index, block_db=a_block_store(stored))
    errors = a_refused_getdata(node, Inventory(type_code, wanted))
    refusal = f"stored block hashes to {stored.header.hash.hex()}, not {wanted.hex()}"
    assert errors == [f"Cannot load block from disk ({refusal}), disconnecting peer=0"]


def test_a_witness_block_is_served_from_a_record_holding_another_block() -> None:
    """ISS 1990: Core reads a `MSG_WITNESS_BLOCK` with `ReadRawBlock`.

    Which checks no hash, so the record goes out as it is.
    """
    block_index = a_recent_block_index(5)
    asked, stored = a_block(), a_block_with_transactions(2)
    wanted = held_at(block_index, 4, asked)
    node = a_data_node(block_index=block_index, block_db=a_block_store(stored))
    peer = a_peer()
    items = [Inventory(InventoryType.MSG_WITNESS_BLOCK, wanted)]
    getdata(node, GetData(items).serialize(), peer)
    assert peer.sent == [a_wire_block(stored, include_witness=True)]
    assert not peer.stopped


def a_record_missing_its_work() -> bytes:
    """Build a stored block under a target its header's hash cannot meet."""
    raw = a_block().serialize(check_validity=False)
    # bits 0x03000001, a target of one, at the header's offset 72
    return raw[:72] + bytes.fromhex("01000003") + raw[76:]


def test_a_record_whose_header_misses_its_work_is_refused() -> None:
    """ISS 1990: `ReadBlock` refuses a header missing its proof of work.

    The header is the one asked for.
    """
    raw = a_record_missing_its_work()
    wanted = hash256(raw[:80])[::-1]
    node = a_data_node(
        block_index=a_tall_block_index(0, wanted),
        block_db=SimpleNamespace(get_raw_block=lambda h: raw),
    )
    (error,) = a_refused_getdata(node, Inventory(InventoryType.MSG_BLOCK, wanted))
    assert error.startswith("Cannot load block from disk (")
    assert "stored block hashes" not in error


def test_a_record_missing_its_work_under_another_hash_is_refused_for_its_work() -> None:
    """ISS 1990: the work is refused first, as `ReadBlock` checks it first.

    The record both misses its work and holds another block than the one
    asked for.
    """
    raw = a_record_missing_its_work()
    stored = hash256(raw[:80])[::-1]
    wanted = a_block().header.hash
    assert wanted != stored
    node = a_data_node(
        block_index=a_tall_block_index(0, wanted),
        block_db=SimpleNamespace(get_raw_block=lambda h: raw),
    )
    (error,) = a_refused_getdata(node, Inventory(InventoryType.MSG_BLOCK, wanted))
    assert error.startswith(
        "Cannot load block from disk (invalid proof-of-work: hash above the target)"
    )


@pytest.mark.parametrize("forged", [False, True])
def test_a_signet_record_is_served_only_with_its_solution(*, forged: bool) -> None:
    """ISS 1990: on signet `ReadBlock` also checks the block's solution.

    The forged record changes one byte of the solution's signature, which
    leaves the header the one asked for.
    """
    block_hex = _SIGNET_BLOCKS[0]
    if forged:
        block_hex = block_hex.replace("2591c23e7e01", "2691c23e7e01")
    raw = bytes.fromhex(block_hex)
    wanted = hash256(raw[:80])[::-1]
    node = a_data_node(
        block_index=a_tall_block_index(0, wanted),
        block_db=SimpleNamespace(get_raw_block=lambda h: raw),
    )
    node.chain = node.config.chain = SigNet()
    item = Inventory(InventoryType.MSG_BLOCK, wanted)
    if forged:
        (error,) = a_refused_getdata(node, item)
        assert "bad-signet-blksig" in error
        return
    peer = a_peer()
    getdata(node, GetData([item]).serialize(), peer)
    block = Block.parse(raw, check_validity=False)
    assert peer.sent == [a_wire_block(block, include_witness=False)]


def test_a_forged_signet_record_under_another_hash_is_refused_first() -> None:
    """ISS 1990: on signet the solution is refused before the hash.

    The record's solution is forged and it holds another block than the
    one asked for.
    """
    raw = bytes.fromhex(_SIGNET_BLOCKS[0].replace("2591c23e7e01", "2691c23e7e01"))
    wanted = a_block().header.hash
    assert wanted != hash256(raw[:80])[::-1]
    node = a_data_node(
        block_index=a_tall_block_index(0, wanted),
        block_db=SimpleNamespace(get_raw_block=lambda h: raw),
    )
    node.chain = node.config.chain = SigNet()
    (error,) = a_refused_getdata(node, Inventory(InventoryType.MSG_BLOCK, wanted))
    assert "bad-signet-blksig" in error
    assert "stored block hashes" not in error


def test_a_forged_signet_record_missing_its_work_is_refused_for_its_work() -> None:
    """ISS 1990: on signet the work is refused before the solution.

    The record misses its work and its solution is forged; the header is
    the one asked for.
    """
    forged = _SIGNET_BLOCKS[0].replace("2591c23e7e01", "2691c23e7e01")
    raw = bytes.fromhex(forged)
    # bits 0x03000001, a target of one, at the header's offset 72
    raw = raw[:72] + bytes.fromhex("01000003") + raw[76:]
    wanted = hash256(raw[:80])[::-1]
    node = a_data_node(
        block_index=a_tall_block_index(0, wanted),
        block_db=SimpleNamespace(get_raw_block=lambda h: raw),
    )
    node.chain = node.config.chain = SigNet()
    (error,) = a_refused_getdata(node, Inventory(InventoryType.MSG_BLOCK, wanted))
    assert "invalid proof-of-work: hash above the target" in error
    assert "bad-signet-blksig" not in error


def a_tall_block_index(length: int, *held: bytes) -> Any:
    """Build a `block_index` double `length` blocks tall, then `held` on top.

    Every block is on the active chain, height by hash, so that a `getdata`
    for any of them passes `_block_request_allowed`.
    """
    active_chain = [height.to_bytes(32, "big") for height in range(length)]
    active_chain.extend(held)
    header_dict = {
        block_hash: SimpleNamespace(index=height)
        for height, block_hash in enumerate(active_chain)
    }
    return SimpleNamespace(
        active_chain=active_chain,
        header_dict=header_dict,
        get_block_info=header_dict.__getitem__,
    )


def held_at(block_index: Any, height: int, block: Block) -> bytes:
    """Put `block`'s hash at `height` of a `block_index` double; return it.

    `a_block_store` answers its block under every hash. `getdata` serves
    a stored `MSG_BLOCK` only under its own hash.
    """
    held = block.header.hash
    block_index.header_dict[held] = block_index.header_dict.pop(
        block_index.active_chain[height]
    )
    block_index.active_chain[height] = held
    return held


def test_a_pruned_node_disconnects_a_getdata_below_its_own_retained_depth() -> None:
    """A pruned node disconnects rather than silently drops a stale request.

    Core's own `ProcessGetBlockData` (`net_processing.cpp`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag): "Avoid leaking
    prune-height by never sending blocks below the NODE_NETWORK_LIMITED
    threshold" -- fired on height alone, whether or not this node still
    happens to hold the block asked for, which is why the store here
    still answers one.
    """
    block_index = a_tall_block_index(MIN_BLOCKS_TO_KEEP + 10)
    node = a_data_node(block_index=block_index, block_db=a_block_store(a_block()))
    node.config.pruned = True
    peer = a_peer()
    old_hash = block_index.active_chain[0]
    items = [Inventory(InventoryType.MSG_BLOCK, old_hash)]
    getdata(node, GetData(items).serialize(), peer)
    assert not peer.sent
    assert peer.stopped == [True]


def test_a_pruned_node_serves_a_block_within_its_own_retained_depth() -> None:
    """A pruned node still answers a `getdata` inside `MIN_BLOCKS_TO_KEEP`."""
    block_index = a_tall_block_index(MIN_BLOCKS_TO_KEEP + 10)
    block = a_block()
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    node.config.pruned = True
    peer = a_peer()
    recent_hash = held_at(block_index, -1, block)
    items = [Inventory(InventoryType.MSG_BLOCK, recent_hash)]
    getdata(node, GetData(items).serialize(), peer)
    assert peer.sent == [a_wire_block(block, include_witness=False)]
    assert not peer.stopped


def test_a_fresh_node_serves_its_genesis_block(tmp_path: Path) -> None:
    """A `getdata` for genesis is answered from `block_db`, as Core answers it.

    The store is a real node's, fresh, with nothing connected past
    genesis (btclib-org/btclib-node#1072).
    """
    genesis = RegTest().genesis_block
    with unstarted_node_context(tmp_path) as real:
        node = a_data_node(
            block_index=a_tall_block_index(0, genesis.header.hash),
            block_db=real.block_db,
        )
        peer = a_peer()
        items = [Inventory(InventoryType.MSG_BLOCK, genesis.header.hash)]
        getdata(node, GetData(items).serialize(), peer)
    assert peer.sent == [a_wire_block(genesis, include_witness=False)]


def test_an_unpruned_node_never_disconnects_over_a_stale_getdata() -> None:
    """`Config.pruned=False` never reaches `_below_prune_threshold` at all."""
    block_index = a_tall_block_index(MIN_BLOCKS_TO_KEEP + 10)
    node = a_data_node(block_index=block_index, block_db=a_block_store(None))
    peer = a_peer()
    old_hash = block_index.active_chain[0]
    items = [Inventory(InventoryType.MSG_BLOCK, old_hash)]
    getdata(node, GetData(items).serialize(), peer)
    assert not peer.sent
    assert not peer.stopped


def test_a_pruned_node_ignores_a_hash_it_has_never_indexed() -> None:
    """A hash the block index has never seen is silence, not a disconnect.

    Core's own `!pindex: return;`, immediately ahead of the check
    `_below_prune_threshold` mirrors.
    """
    block_index = a_tall_block_index(MIN_BLOCKS_TO_KEEP + 10)
    node = a_data_node(block_index=block_index, block_db=a_block_store(None))
    node.config.pruned = True
    peer = a_peer()
    items = [Inventory(InventoryType.MSG_BLOCK, b"\xff" * 32)]
    getdata(node, GetData(items).serialize(), peer)
    assert not peer.sent
    assert not peer.stopped


def test_a_pruned_node_s_own_threshold_is_strictly_greater_than_the_buffer() -> None:
    """`MIN_BLOCKS_TO_KEEP + 2` behind the tip is still served, one past is not.

    Core's own check is `>`, not `>=` (`ProcessGetBlockData`, at
    bitcoin/bitcoin@f0de87f040, the v32.1 tag), so a block sitting
    exactly at the "+ 2 for possible races" buffer is inside it rather
    than past it.
    """
    length = MIN_BLOCKS_TO_KEEP + 10
    block_index = a_tall_block_index(length)
    block = a_block()
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    node.config.pruned = True
    tip_index = length - 1

    peer = a_peer()
    at_buffer_hash = held_at(block_index, tip_index - (MIN_BLOCKS_TO_KEEP + 2), block)
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_BLOCK, at_buffer_hash)]).serialize(),
        peer,
    )
    assert peer.sent
    assert not peer.stopped

    peer = a_peer()
    past_buffer_hash = block_index.active_chain[tip_index - (MIN_BLOCKS_TO_KEEP + 3)]
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_BLOCK, past_buffer_hash)]).serialize(),
        peer,
    )
    assert not peer.sent
    assert peer.stopped == [True]


def a_block_with_transactions(count: int) -> Block:
    """Build a block of a coinbase and `count` more transactions.

    Each carries a witness, so that its wtxid is not its txid. The merkle
    root is not recomputed: what is under test is how the transactions
    are carried, not whether the block is valid.
    """
    block = a_block()
    extra = [generate_random_transaction() for _ in range(count)]
    for transaction in extra:
        transaction.vin[0].script_witness = Witness([b"\x01" * 3])
    return Block(block.header, [block.transactions[0], *extra], check_validity=False)


def test_a_compact_block_reconstructs_from_a_pool_holding_the_rest() -> None:
    """ISS 1206: Core's `CBlockHeaderAndShortTxIDs`, coinbase prefilled."""
    block = a_block_with_transactions(3)
    compact = compact_block(block, 7)
    assert [p.index for p in compact.prefilled_txns] == [0]
    assert compact.tx_count == 4
    assert reconstruct(compact).missing_indexes == [1, 2, 3]
    partial = reconstruct(compact, block.transactions[1:])
    assert not partial.missing_indexes
    filled = partial.fill(check_validity=False)
    assert filled.transactions == block.transactions


def a_recent_block_index(length: int, *, age: float = 0) -> Any:
    """Build a `block_index` double whose tip is `age` seconds old."""
    block_index = a_tall_block_index(length)
    tip = block_index.header_dict[block_index.active_chain[-1]]
    tip.header = SimpleNamespace(time=datetime.fromtimestamp(time.time() - age, UTC))
    return block_index


@pytest.mark.parametrize(
    ("depth", "age", "compact"),
    [
        (MAX_CMPCTBLOCK_DEPTH, 0, True),
        (MAX_CMPCTBLOCK_DEPTH + 1, 0, False),
        (0, 20 * 600 + 60, False),
        (0, 20 * 600 - 60, True),
    ],
    ids=["at-depth", "past-depth", "stale-tip", "recent-tip"],
)
def test_a_cmpct_block_item_is_answered_as_core_answers_it(
    *, depth: int, age: float, compact: bool
) -> None:
    """ISS 1206: `cmpctblock` near a recent tip, the witness block otherwise."""
    length = MAX_CMPCTBLOCK_DEPTH + 10
    block_index = a_recent_block_index(length, age=age)
    block = a_block_with_transactions(2)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    peer = a_peer()
    wanted = held_at(block_index, length - 1 - depth, block)
    items = [Inventory(InventoryType.MSG_CMPCT_BLOCK, wanted)]
    getdata(node, GetData(items).serialize(), peer)
    (answer,) = peer.sent
    if compact:
        assert isinstance(answer, CmpctBlock)
        assert answer.header == block.header
    else:
        assert answer == a_wire_block(block, include_witness=True)


def test_a_cmpct_block_item_of_a_block_not_held_is_not_answered() -> None:
    """A recent block the store lost is silence, as a full block is."""
    length = MAX_CMPCTBLOCK_DEPTH + 10
    block_index = a_recent_block_index(length)
    node = a_data_node(block_index=block_index, block_db=a_block_store(None))
    peer = a_peer()
    wanted = block_index.active_chain[length - 1]
    items = [Inventory(InventoryType.MSG_CMPCT_BLOCK, wanted)]
    getdata(node, GetData(items).serialize(), peer)
    assert not peer.sent


def a_most_recent(block: Block, block_hash: bytes) -> Any:
    """Build a `node.most_recent_block` double for `block` under `block_hash`.

    Its `cmpctblock` carries the nonce 99, which a fresh one is not
    expected to draw.
    """
    return SimpleNamespace(
        block=block, hash=block_hash, compact=compact_block(block, 99)
    )


@pytest.mark.parametrize("recent", [True, False])
def test_a_cmpct_block_item_of_the_most_recent_block_is_the_one_announced(
    *, recent: bool
) -> None:
    """ISS 1336: Core resends `m_most_recent_compact_block`, nonce included.

    Any other block is built again, under a fresh nonce.
    """
    length = MAX_CMPCTBLOCK_DEPTH + 10
    block_index = a_recent_block_index(length)
    block = a_block_with_transactions(2)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    wanted = held_at(block_index, length - 1, block)
    node.most_recent_block = a_most_recent(
        block, wanted if recent else block_index.active_chain[length - 2]
    )
    peer = a_peer()
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_CMPCT_BLOCK, wanted)]).serialize(),
        peer,
    )
    (answer,) = peer.sent
    assert isinstance(answer, CmpctBlock)
    assert (answer.nonce == 99) == recent


def test_a_cmpct_block_item_past_the_depth_is_the_block_whatever_was_cached() -> None:
    """ISS 1336: Core tests the depth before it looks at the cache."""
    length = MAX_CMPCTBLOCK_DEPTH + 10
    block_index = a_recent_block_index(length)
    block = a_block_with_transactions(2)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    wanted = block_index.active_chain[length - 2 - MAX_CMPCTBLOCK_DEPTH]
    node.most_recent_block = a_most_recent(block, wanted)
    peer = a_peer()
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_CMPCT_BLOCK, wanted)]).serialize(),
        peer,
    )
    assert peer.sent == [BlockMsg(block, include_witness=True, check_validity=False)]


@pytest.mark.parametrize("recent", [True, False])
def test_a_block_item_of_the_most_recent_block_is_not_read_from_the_store(
    *, recent: bool
) -> None:
    """ISS 1612: Core serves `a_recent_block` ahead of the disk read."""
    length = 5
    block_index = a_recent_block_index(length)
    block = a_block_with_transactions(2)
    reads: list[bytes] = []

    def get_raw_block(block_hash: bytes) -> bytes:
        reads.append(block_hash)
        return block.serialize(check_validity=False)

    node = a_data_node(
        block_index=block_index, block_db=SimpleNamespace(get_raw_block=get_raw_block)
    )
    wanted = block_index.active_chain[length - 1]
    node.most_recent_block = a_most_recent(
        block, wanted if recent else block_index.active_chain[length - 2]
    )
    peer = a_peer()
    item = Inventory(InventoryType.MSG_WITNESS_BLOCK, wanted)
    getdata(node, GetData([item]).serialize(), peer)
    served = (
        BlockMsg(block, include_witness=True, check_validity=False)
        if recent
        else a_wire_block(block, include_witness=True)
    )
    assert peer.sent == [served]
    assert reads == ([] if recent else [wanted])


def a_block_store(block: Block | None) -> Any:
    """Build a `block_db` holding `block` under every hash, or nothing."""
    return SimpleNamespace(
        get_raw_block=lambda h: (
            None if block is None else block.serialize(check_validity=False)
        ),
        has_block=lambda h: block is not None,
    )


def a_store_of(*blocks: Block) -> Any:
    """Build a `block_db` holding each of `blocks` under its own hash."""
    held = {
        block.header.hash: block.serialize(check_validity=False) for block in blocks
    }
    return SimpleNamespace(get_raw_block=held.get)


def test_getblocktxn_is_answered_with_the_transactions_asked_for() -> None:
    """ISS 1206: Core's `SendBlockTransactions`, in the order requested."""
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    block = a_block_with_transactions(3)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    peer = a_peer()
    wanted = held_at(block_index, length - 1 - MAX_BLOCKTXN_DEPTH, block)
    getblocktxn(node, GetBlockTxn(wanted, [1, 3]).serialize(), peer)
    (answer,) = peer.sent
    assert answer == BlockTxn(wanted, [block.transactions[1], block.transactions[3]])


def test_a_getblocktxn_with_octets_past_its_indexes_is_answered() -> None:
    """ISS 2097: Core's `GETBLOCKTXN` reads the indexes, and no further."""
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    block = a_block_with_transactions(3)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    peer = a_peer()
    wanted = held_at(block_index, length - 1 - MAX_BLOCKTXN_DEPTH, block)
    getblocktxn(node, GetBlockTxn(wanted, [2]).serialize() + b"\x00", peer)
    (answer,) = peer.sent
    assert answer == BlockTxn(wanted, [block.transactions[2]])


def a_counting_store(*blocks: Block) -> tuple[Any, list[bytes]]:
    """Build a `block_db` holding each block under its hash, and its reads."""
    held = {
        block.header.hash: block.serialize(check_validity=False) for block in blocks
    }
    reads: list[bytes] = []

    def get_raw_block(block_hash: bytes) -> bytes | None:
        reads.append(block_hash)
        return held.get(block_hash)

    return SimpleNamespace(get_raw_block=get_raw_block, has_block=lambda h: True), reads


def test_a_repeated_getblocktxn_reads_the_block_once() -> None:
    """ISS 1954: a block read for `getblocktxn` is kept, and answers again."""
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    block = a_block_with_transactions(3)
    block_db, reads = a_counting_store(block)
    node = a_data_node(block_index=block_index, block_db=block_db)
    peer = a_peer()
    wanted = held_at(block_index, length - 1 - MAX_BLOCKTXN_DEPTH, block)
    getblocktxn(node, GetBlockTxn(wanted, [1, 3]).serialize(), peer)
    getblocktxn(node, GetBlockTxn(wanted, [2]).serialize(), peer)
    assert peer.sent == [
        BlockTxn(wanted, [block.transactions[1], block.transactions[3]]),
        BlockTxn(wanted, [block.transactions[2]]),
    ]
    assert reads == [wanted]


def test_a_block_kept_for_getblocktxn_goes_once_past_the_depth() -> None:
    """ISS 1954: a block read drops those `MAX_BLOCKTXN_DEPTH` cannot reach."""
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    blocks = [a_block_with_transactions(1) for _ in range(3)]
    block_db, reads = a_counting_store(*blocks)
    node = a_data_node(block_index=block_index, block_db=block_db)
    deepest = held_at(block_index, length - 1 - MAX_BLOCKTXN_DEPTH, blocks[0])
    above = held_at(block_index, length - MAX_BLOCKTXN_DEPTH, blocks[1])
    for wanted in (deepest, above):
        getblocktxn(node, GetBlockTxn(wanted, [1]).serialize(), a_peer())
    assert set(node.blocktxn_blocks) == {deepest, above}
    tip = blocks[2].header.hash
    block_index.active_chain.append(tip)
    block_index.header_dict[tip] = SimpleNamespace(index=length)
    getblocktxn(node, GetBlockTxn(tip, [1]).serialize(), a_peer())
    assert set(node.blocktxn_blocks) == {above, tip}
    assert reads == [deepest, above, tip]


def test_a_getblocktxn_above_the_tip_is_answered_and_not_kept() -> None:
    """ISS 1954: a block read above the tip is answered and not kept.

    Every stored block above the tip can be asked for: the download
    window's, and while `NodeStatus.Reindexing` holds, the stored chain
    still to connect. Keeping them would not be bounded by
    `MAX_BLOCKTXN_DEPTH`.
    """
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    block = a_block_with_transactions(1)
    above = block.header.hash
    block_index.header_dict[above] = SimpleNamespace(index=length)
    block_db, reads = a_counting_store(block)
    node = a_data_node(block_index=block_index, block_db=block_db)
    peer = a_peer()
    for _ in range(2):
        getblocktxn(node, GetBlockTxn(above, [1]).serialize(), peer)
    assert peer.sent == [BlockTxn(above, [block.transactions[1]])] * 2
    assert reads == [above, above]
    assert not node.blocktxn_blocks


def test_the_blocks_kept_for_getblocktxn_are_capped() -> None:
    """ISS 1954: a stale block within the depth drops the lowest kept."""
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    blocks = [a_block_with_transactions(1) for _ in range(MAX_BLOCKTXN_DEPTH + 2)]
    stale = blocks[-1].header.hash
    block_index.header_dict[stale] = SimpleNamespace(index=length - 1)
    block_db, reads = a_counting_store(*blocks)
    node = a_data_node(block_index=block_index, block_db=block_db)
    first = length - 1 - MAX_BLOCKTXN_DEPTH
    reachable = [
        held_at(block_index, height, block)
        for height, block in enumerate(blocks[:-1], start=first)
    ]
    for wanted in (*reachable, stale):
        getblocktxn(node, GetBlockTxn(wanted, [1]).serialize(), a_peer())
    assert set(node.blocktxn_blocks) == {*reachable[1:], stale}
    assert reads == [*reachable, stale]


@pytest.mark.parametrize(
    ("type_code", "by_wtxid", "witness"),
    [
        (InventoryType.MSG_TX, False, False),
        (InventoryType.MSG_WITNESS_TX, False, True),
        (InventoryType.MSG_WTX, True, True),
    ],
)
def test_a_transaction_of_the_most_recent_block_is_served(
    *, type_code: InventoryType, by_wtxid: bool, witness: bool
) -> None:
    """ISS 1607: `FindTxForGetData` falls back to `m_most_recent_block_txs`.

    It holds every transaction under its txid and its wtxid, the mempool
    holds none of them here, and the coinbase is served like the rest.
    """
    block = a_block_with_transactions(2)
    node = a_data_node()
    node.most_recent_block = MostRecentBlock(block, compact_block(block, 99))
    for held in block.transactions:
        peer = a_peer()
        item = Inventory(type_code, held.hash if by_wtxid else held.id)
        getdata(node, GetData([item]).serialize(), peer)
        assert peer.sent == [TxMsg(held, include_witness=witness)]


def test_a_transaction_of_the_most_recent_block_is_not_found_by_the_other_id() -> None:
    """ISS 1607: Core's map is keyed on `GenTxid`, a txid and a wtxid apart."""
    block = a_block_with_transactions(1)
    tx = block.transactions[1]
    assert tx.id != tx.hash
    node = a_data_node()
    node.most_recent_block = MostRecentBlock(block, compact_block(block, 99))
    for type_code, identifier in (
        (InventoryType.MSG_TX, tx.hash),
        (InventoryType.MSG_WTX, tx.id),
    ):
        peer = a_peer()
        item = Inventory(type_code, identifier)
        getdata(node, GetData([item]).serialize(), peer)
        assert peer.sent == [NotFound([item])]


def test_a_transaction_of_the_most_recent_block_needs_a_peer_that_relays() -> None:
    """ISS 1607: `ProcessGetData` skips transaction items for such a peer."""
    block = a_block_with_transactions(1)
    node = a_data_node()
    node.most_recent_block = MostRecentBlock(block, compact_block(block, 99))
    peer = a_peer(relay_tx=False)
    item = Inventory(InventoryType.MSG_WTX, block.transactions[1].hash)
    getdata(node, GetData([item]).serialize(), peer)
    assert not peer.sent


def test_getblocktxn_for_the_most_recent_block_needs_no_lookup() -> None:
    """ISS 1336: Core answers from `m_most_recent_block` ahead of any lookup.

    Neither the index nor the store holds the block here; a request for
    another hash is silent, as for any block not held.
    """
    block = a_block_with_transactions(3)
    node = a_data_node(block_index=a_tall_block_index(3), block_db=a_block_store(None))
    wanted = block.header.hash
    node.most_recent_block = a_most_recent(block, wanted)
    peer = a_peer()
    getblocktxn(node, GetBlockTxn(wanted, [1, 3]).serialize(), peer)
    assert peer.sent == [
        BlockTxn(wanted, [block.transactions[1], block.transactions[3]])
    ]
    other = a_peer()
    getblocktxn(node, GetBlockTxn(b"\x07" * 32, [1]).serialize(), other)
    assert not other.sent


def test_getblocktxn_for_the_most_recent_block_checks_its_indexes() -> None:
    """ISS 1336: an index past the last transaction is misbehaviour here too."""
    block = a_block_with_transactions(1)
    node = a_data_node(block_index=a_tall_block_index(3), block_db=a_block_store(None))
    node.most_recent_block = a_most_recent(block, block.header.hash)
    peer = a_peer()
    request = GetBlockTxn(block.header.hash, [2])
    with pytest.raises(MisbehavingError, match="out-of-bounds"):
        getblocktxn(node, request.serialize(), peer)
    assert not peer.sent


def test_getblocktxn_with_no_indexes_drops_the_peer_undiscouraged() -> None:
    """ISS 1450: Core's "No legitimate reason to send indexes empty".

    Core sets `fDisconnect` rather than calling `Misbehaving`, so this
    is `conn.stop()` directly and not a `MisbehavingError` -- no answer
    sent, and the peer dropped rather than discouraged.
    """
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    block = a_block_with_transactions(3)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    peer = a_peer()
    wanted = block_index.active_chain[length - 1 - MAX_BLOCKTXN_DEPTH]
    getblocktxn(node, GetBlockTxn(wanted, []).serialize(), peer)
    assert not peer.sent
    assert peer.stopped == [True]


def test_the_bloom_and_mempool_messages_are_dispatched_to_their_callbacks() -> None:
    """ISS 1971: `handle_p2p` runs only what the `callbacks` table names."""
    assert cb.callbacks["mempool"] is mempool
    assert cb.callbacks["filterload"] is filterload
    assert cb.callbacks["filteradd"] is filteradd
    assert cb.callbacks["filterclear"] is filterclear


@pytest.mark.parametrize(
    "permissions",
    [
        NetPermissionFlags.NONE,
        # Core offers this peer `NODE_BLOOM` and keeps it
        NetPermissionFlags.BLOOM_FILTER,
        NetPermissionFlags.ALL,
    ],
)
def test_a_bloom_filter_message_drops_a_peer_that_cannot_use_it(
    permissions: NetPermissionFlags,
) -> None:
    """ISS 1971: the node offers no `NODE_BLOOM`, so it disconnects, as Core."""
    for handler, message in (
        (filterload, "filterload"),
        (filteradd, "filteradd"),
        (filterclear, "filterclear"),
    ):
        node = a_handshake_node()
        lines = logged_lines(node)
        peer = a_peer(permissions=permissions)
        handler(node, b"", peer)
        assert peer.stopped == [True], message
        assert not peer.sent
        assert lines == [
            f"{message} received despite not offering bloom services, peer=0"
        ]


@pytest.mark.parametrize(
    "permissions",
    [
        NetPermissionFlags.NONE,
        # Core offers this peer `NODE_BLOOM` and keeps it
        NetPermissionFlags.BLOOM_FILTER,
        NetPermissionFlags.RELAY,
        NetPermissionFlags.FORCE_RELAY,
        # one of the two bits of `NO_BAN`: Core's `HasPermission` needs both
        NetPermissionFlags.DOWNLOAD,
        NetPermissionFlags.ADDR,
    ],
)
def test_a_mempool_request_drops_a_peer_without_the_mempool_permission(
    permissions: NetPermissionFlags,
) -> None:
    """ISS 1971: Core's "mempool request with bloom filters disabled"."""
    node = a_handshake_node()
    lines = logged_lines(node)
    peer = a_peer(permissions=permissions)
    mempool(node, b"", peer)
    assert peer.stopped == [True]
    assert not peer.sent
    assert lines == ["mempool request with bloom filters disabled, peer=0"]


def test_a_noban_peer_asking_for_the_mempool_is_ignored_not_dropped() -> None:
    """ISS 1971: Core keeps a `noban` peer, logs nothing and answers nothing."""
    node = a_handshake_node()
    lines = logged_lines(node)
    peer = a_peer(permissions=NetPermissionFlags.NO_BAN)
    mempool(node, b"", peer)
    assert peer.stopped == []
    assert not peer.sent
    assert not lines


def test_a_mempool_peer_is_answered_nothing_and_kept() -> None:
    """ISS 1971: Core answers it with its mempool; this node has no BIP35."""
    node = a_handshake_node()
    lines = logged_lines(node)
    peer = a_peer(permissions=NetPermissionFlags.MEMPOOL)
    mempool(node, b"", peer)
    assert peer.stopped == []
    assert not peer.sent
    assert not lines


def test_getblocktxn_past_the_last_transaction_is_misbehaviour() -> None:
    """ISS 1206: "getblocktxn with out-of-bounds tx indices".

    Core calls `Misbehaving`, so this is the `MisbehavingError` that
    `p2p.main` discourages the peer for, not a bare `BTClibValueError`.
    """
    block_index = a_tall_block_index(3)
    block = a_block_with_transactions(1)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    peer = a_peer()
    request = GetBlockTxn(held_at(block_index, 2, block), [2])
    with pytest.raises(MisbehavingError, match="out-of-bounds"):
        getblocktxn(node, request.serialize(), peer)
    assert not peer.sent


def test_getblocktxn_for_an_older_block_is_answered_with_the_block() -> None:
    """ISS 1206: past `MAX_BLOCKTXN_DEPTH` Core serves the witness block."""
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_tall_block_index(length)
    block = a_block_with_transactions(2)
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    peer = a_peer()
    wanted = block_index.active_chain[length - 2 - MAX_BLOCKTXN_DEPTH]
    getblocktxn(node, GetBlockTxn(wanted, [1]).serialize(), peer)
    assert peer.sent == [a_wire_block(block, include_witness=True)]


@pytest.mark.parametrize(
    ("indexed", "has_block"),
    [(True, False), (False, False), (True, True)],
    ids=["not-stored", "unindexed", "pruned-meanwhile"],
)
def test_getblocktxn_for_a_block_not_held_is_silent(
    *, indexed: bool, has_block: bool
) -> None:
    """ISS 1206: "a getblocktxn for a block we don't have" gets nothing.

    `pruned-meanwhile` is a block pruned between `has_block` and the read.
    """
    block_index = a_tall_block_index(3)
    block_db = SimpleNamespace(
        get_raw_block=lambda h: None, has_block=lambda h: has_block
    )
    node = a_data_node(block_index=block_index, block_db=block_db)
    peer = a_peer()
    wanted = block_index.active_chain[-1] if indexed else b"\xee" * 32
    getblocktxn(node, GetBlockTxn(wanted, [0]).serialize(), peer)
    assert not peer.sent
    assert not peer.stopped


def a_raw_store(raw: bytes) -> Any:
    """Build a `block_db` holding the octets `raw` under every hash."""
    return SimpleNamespace(
        get_raw_block=lambda h: raw,
        has_block=lambda h: True,
    )


def a_refused_getblocktxn(node: Any, wanted: bytes) -> str:
    """Send `getblocktxn` for `wanted`, check it ends the node; return why.

    Core asserts that the read succeeds. Nothing is sent, and the peer is
    not dropped here.
    """
    node.terminate_flag = threading.Event()
    peer = a_peer()
    with pytest.raises(ChainstateInconsistencyError) as raised:
        getblocktxn(node, GetBlockTxn(wanted, [0]).serialize(), peer)
    assert node.terminate_flag.is_set()
    assert not peer.sent
    assert not peer.stopped
    return str(raised.value)


def test_getblocktxn_refuses_a_record_holding_another_block() -> None:
    """ISS 2002: Core reads the block with `ReadBlock(..., req.blockhash)`.

    The block asked for is within `MAX_BLOCKTXN_DEPTH` of the tip, and the
    store holds another one under its hash.
    """
    length = MAX_BLOCKTXN_DEPTH + 10
    block_index = a_recent_block_index(length)
    asked, stored = a_block(), a_block_with_transactions(2)
    assert asked.header.hash != stored.header.hash
    wanted = held_at(block_index, length - 1 - MAX_BLOCKTXN_DEPTH, asked)
    node = a_data_node(block_index=block_index, block_db=a_block_store(stored))
    refusal = f"stored block hashes to {stored.header.hash.hex()}, not {wanted.hex()}"
    assert a_refused_getblocktxn(node, wanted) == (
        f"cannot read block {wanted.hex()} from the store: {refusal}"
    )
    assert not node.blocktxn_blocks


def test_getblocktxn_refuses_a_record_whose_header_misses_its_work() -> None:
    """ISS 2002: `ReadBlock` refuses a header missing its proof of work."""
    raw = a_record_missing_its_work()
    wanted = hash256(raw[:80])[::-1]
    node = a_data_node(
        block_index=a_tall_block_index(0, wanted),
        block_db=a_raw_store(raw),
    )
    error = a_refused_getblocktxn(node, wanted)
    assert "invalid proof-of-work: hash above the target" in error


def test_getblocktxn_refuses_a_signet_record_with_a_forged_solution() -> None:
    """ISS 2002: on signet `ReadBlock` also checks the block's solution."""
    forged = _SIGNET_BLOCKS[0].replace("2591c23e7e01", "2691c23e7e01")
    raw = bytes.fromhex(forged)
    wanted = hash256(raw[:80])[::-1]
    node = a_data_node(
        block_index=a_tall_block_index(0, wanted),
        block_db=a_raw_store(raw),
    )
    node.chain = node.config.chain = SigNet()
    assert "bad-signet-blksig" in a_refused_getblocktxn(node, wanted)


@pytest.mark.parametrize("held", [False, True], ids=["not-held", "held"])
def test_getblocktxn_on_a_pruned_node_is_silent_for_a_block_it_lacks(
    *, held: bool
) -> None:
    """ISS 1206: Core's `BLOCK_HAVE_DATA` return comes ahead of the depth.

    A block indexed but not held, whether never downloaded or pruned away,
    is not queued for the `getdata` whose prune threshold would drop the
    peer; one still held that deep is, and does, as Core's
    `ProcessGetBlockData` does.
    """
    block_index = a_tall_block_index(MIN_BLOCKS_TO_KEEP + 10)
    node = a_data_node(
        block_index=block_index, block_db=a_block_store(a_block() if held else None)
    )
    node.config.pruned = True
    peer = a_peer()
    getblocktxn(node, GetBlockTxn(block_index.active_chain[0], [0]).serialize(), peer)
    assert not peer.sent
    assert peer.stopped == ([True] if held else [])


def test_an_inventory_of_neither_kind_is_skipped() -> None:
    """A `getdata` item of neither family is popped and skipped."""
    node = a_data_node(block_db=a_block_store(None))
    peer = a_peer()
    items = [Inventory(InventoryType.UNDEFINED, b"\x11" * 32)]
    getdata(node, GetData(items).serialize(), peer)
    assert not peer.sent
    assert not peer.stopped
    assert peer.id not in node.pending_getdata


@pytest.mark.parametrize("indexed", [True, False], ids=["held", "unindexed"])
def test_a_getdata_for_a_filtered_block_drops_the_peer(*, indexed: bool) -> None:
    """ISS 1949: a `getdata` for a filtered block drops the peer.

    Core master: "A filtered-block can only ever be requested if we offer
    NODE_BLOOM", checked first in `ProcessGetBlockData`, so a hash the
    node never indexed drops the peer as a held block does.
    """
    block_index = a_tall_block_index(3)
    node = a_data_node(block_index=block_index, block_db=a_block_store(a_block()))
    peer = a_peer()
    wanted = block_index.active_chain[-1] if indexed else b"\xee" * 32
    items = [Inventory(InventoryType.MSG_FILTERED_BLOCK, wanted)]
    getdata(node, GetData(items).serialize(), peer)
    assert not peer.sent
    assert peer.stopped == [True]


def test_getdata_pauses_once_the_queue_is_full_and_registers_the_rest() -> None:
    """`getdata` serves nothing while `conn.pause_send` is set.

    Nothing is sent -- the peer was already paused before this request
    arrived -- and the item is left on `node.pending_getdata`,
    keyed by the connection's own id, for `p2p.main.resume_getdata` to
    pick up later.
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    peer = a_peer(pause_send=True)
    item = Inventory(InventoryType.MSG_WTX, transaction.hash)
    getdata(node, GetData([item]).serialize(), peer)
    assert not peer.sent
    conn, items = node.pending_getdata[peer.id]
    assert conn is peer
    assert list(items) == [item]


def test_a_paused_getdata_answer_resumes_once_the_queue_drains() -> None:
    """Calling `advance_getdata` again once the queue drains finishes it.

    The same call `p2p.main.resume_getdata` makes on a later pass of
    `Node`'s own loop, driven directly here: what is owed to this
    module is that it picks the paused request up correctly, not the
    polling loop around it, which `tests/unit/p2p/main_test.py` already
    covers.
    """
    transaction = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    peer = a_peer(pause_send=True, last_inv_sequence=mempool.sequence)
    item = Inventory(InventoryType.MSG_WTX, transaction.hash)
    getdata(node, GetData([item]).serialize(), peer)
    assert not peer.sent
    _conn, items = node.pending_getdata[peer.id]

    peer.pause_send = False
    assert advance_getdata(node, peer, items) is True
    assert not items
    (answer,) = peer.sent
    assert isinstance(answer, TxMsg)
    assert answer.tx == transaction


def test_getdata_notfound_covers_only_what_a_call_actually_served() -> None:
    """`notfound` batches misses served this call, not ones still pending.

    A miss found before the pause is reported; an item never reached
    because the pause came first is left on
    `node.pending_getdata` instead, unreported until a later call
    actually gets to it -- matching Core's own `vNotFound`, built fresh
    by every `ProcessGetData` call rather than carried across them.
    """
    held = a_transaction()
    mempool = Mempool(Logger(debug=True))
    mempool.add_tx(held)
    node = a_data_node(mempool=mempool)
    missing = Inventory(InventoryType.MSG_TX, b"\x11" * 32)
    hit = Inventory(InventoryType.MSG_WTX, held.hash)
    never_reached = Inventory(InventoryType.MSG_TX, b"\x22" * 32)

    peer = a_peer(last_inv_sequence=mempool.sequence)
    sent = peer.sent

    def send_then_fill(msg: Any) -> None:
        sent.append(msg)
        # stands in for what `Connection.send` would do: this send fills
        # the queue past the bound, pausing before `never_reached`
        peer.pause_send = True

    peer.send = send_then_fill
    getdata(node, GetData([missing, hit, never_reached]).serialize(), peer)

    tx_answer, notfound_answer = peer.sent
    assert isinstance(tx_answer, TxMsg)
    assert isinstance(notfound_answer, NotFound)
    assert notfound_answer.items == (missing,)
    _conn, items = node.pending_getdata[peer.id]
    assert list(items) == [never_reached]


def test_getdata_stops_sending_once_the_connection_closes_mid_answer() -> None:
    """`getdata` stops serving once the peer's own connection has closed.

    The same shape `get_cfilters`'s own pacing already has: `conn.status`
    turns `P2pConnStatus.Closed` partway through the request, and
    nothing further in it is worth serializing -- and a connection
    found closed is dropped rather than parked, nothing more ever being
    owed to it.
    """
    transactions = [a_transaction() for _ in range(4)]
    mempool = Mempool(Logger(debug=True))
    for transaction in transactions:
        mempool.add_tx(transaction)
    node = a_data_node(mempool=mempool)
    peer = a_peer(last_inv_sequence=mempool.sequence)
    sent = peer.sent

    def send_then_close(msg: Any) -> None:
        sent.append(msg)
        if len(sent) == 2:
            peer.status = P2pConnStatus.Closed

    peer.send = send_then_close
    items = [Inventory(InventoryType.MSG_WTX, tx.hash) for tx in transactions]
    getdata(node, GetData(items).serialize(), peer)
    assert len(peer.sent) == 2
    assert peer.id not in node.pending_getdata


class FakeHeaderIndex:
    """A block index stand-in with fixed `add_headers` answer and tip status."""

    def __init__(
        self,
        tip: bytes | None = None,
        *,
        refuse: bool = False,
        header_index_tip: bytes = b"\xff" * 32,
    ) -> None:
        """Fix `add_headers`'s return, whether it raises, and the tip."""
        self.tip = tip
        self.refuse = refuse
        self.header_index = [header_index_tip]
        self.header_index_pos = {header_index_tip: 0}
        self.given: list[BlockHeader] | None = None
        self.punish_cached_invalid: bool | None = None
        # what `update_block_availability` looks a hash up in, and what
        # `headers` asks whether a batch connects: regtest's genesis, the
        # parent of every batch here, where `tip` says the batch connected,
        # so every hash `headers` records for the peer is kept as unknown
        self.header_dict: dict[bytes, Any] = (
            {} if tip is None else {RegTest().genesis.hash: None}
        )
        # every header of as much work as the tip, so that no batch here
        # is a block announcement
        self.active_chain = [header_index_tip]
        self.chainwork: defaultdict[bytes, int] = defaultdict(int)

    def add_headers(
        self, headers: Iterable[BlockHeader], *, punish_cached_invalid: bool = False
    ) -> bytes | None:
        """Record the headers and the flag given, then answer `tip` or raise."""
        self.given = list(headers)
        self.punish_cached_invalid = punish_cached_invalid
        if self.refuse:
            err_msg = "a header failing on its own terms"
            raise BTClibValueError(err_msg)
        return self.tip

    def get_block_locator_hashes(self) -> list[bytes]:
        """Return the one fixed locator hash this stand-in ever answers with."""
        return [b"\x00" * 32]

    def get_block_info(self, block_hash: bytes) -> Any:
        """Answer regtest's genesis for any hash, for the tip's own work.

        Its work is the chain's per-block work, and the tip's own chain work
        is zero, so no batch here is below the anti-DoS threshold.
        """
        return SimpleNamespace(header=RegTest().genesis, index=0)


def test_a_full_batch_extending_the_best_chain_uses_the_usual_locator() -> None:
    """A full batch extending the best chain gets the ordinary locator.

    header_index already reaches an ordinary batch's own tip -- #122 is about a
    fork below it, not this case -- so nothing here should narrow the richer,
    multi-entry locator to a single hash.
    """
    # header_index already reaches an ordinary batch's own tip -- #122 is
    # about a fork below it, not this case -- so nothing here should
    # narrow the richer, multi-entry locator to a single hash
    chain = generate_random_header_chain(2000, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=chain[-1].hash, header_index_tip=chain[-1].hash)
    node.chainstate.block_index = index
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    assert index.given == chain
    (answer,) = peer.sent
    assert isinstance(answer, GetHeaders)
    assert answer.locator == (b"\x00" * 32,)
    assert node.status == NodeStatus.SyncingHeaders


def test_a_full_batch_on_a_live_fork_asks_from_the_fork_s_own_tip() -> None:
    """A full batch on a fork below `header_index`'s tip asks from that tip.

    header_index does not move for a fork arriving below its own tip, so its own
    locator would ask for this same batch again: btclib-org/btclib-node#122.
    """
    # header_index does not move for a fork arriving below its own tip,
    # so its own locator would ask for this same batch again:
    # btclib-org/btclib-node#122
    chain = generate_random_header_chain(2000, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=chain[-1].hash, header_index_tip=b"\xff" * 32)
    node.chainstate.block_index = index
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    (answer,) = peer.sent
    assert isinstance(answer, GetHeaders)
    assert answer.locator == (chain[-1].hash,)
    assert node.status == NodeStatus.SyncingHeaders


def test_a_full_batch_from_nowhere_known_asks_from_what_this_node_knows() -> None:
    """A full batch connecting to nothing known asks from what this node has.

    `add_headers` answers `tip=None` for a batch with no known ancestor, which
    asks with the ordinary locator rather than one built from a tip that was
    never reached.
    """
    chain = generate_random_header_chain(2000, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=None)
    node.chainstate.block_index = index
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    (answer,) = peer.sent
    assert isinstance(answer, GetHeaders)
    assert answer.locator == (b"\x00" * 32,)
    assert node.status == NodeStatus.SyncingHeaders


def test_a_short_batch_from_nowhere_known_asks_from_what_this_node_knows() -> None:
    """A short, unconnecting batch still gets a `getheaders`, not silence.

    A short batch is the ordinary shape of a BIP130 announcement, so it
    is answered as the full-batch case above is, and not left to the
    `len(headers) == 2000` guard alone. btclib-org/btclib-node#233
    """
    chain = generate_random_header_chain(4, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=None)
    node.chainstate.block_index = index
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    (answer,) = peer.sent
    assert isinstance(answer, GetHeaders)
    assert answer.locator == (b"\x00" * 32,)
    # not the ordinary end of a sync either: nothing of this batch
    # connected, so there is nothing to have caught up to
    assert node.status == NodeStatus.SyncingHeaders


def test_a_batch_with_octets_past_its_headers_is_taken() -> None:
    """ISS 2097: Core's `HEADERS` reads the headers, and nothing after them."""
    chain = generate_random_header_chain(4, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=chain[-1].hash, header_index_tip=chain[-1].hash)
    node.chainstate.block_index = index
    headers(node, Headers(chain).serialize() + b"\x00", a_peer())
    assert index.given == chain


@pytest.mark.parametrize(
    "count", [b"\x01", b"\xfd\xfd\x00"], ids=["one octet", "three octets"]
)
def test_a_batch_with_a_transaction_count_is_taken(count: bytes) -> None:
    """ISS 2307: Core's `HEADERS` reads the count and ignores it."""
    chain = generate_random_header_chain(4, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=chain[-1].hash, header_index_tip=chain[-1].hash)
    node.chainstate.block_index = index
    payload = Headers(chain).serialize()
    # the count after the first header: one octet for the batch's own
    # count, then the eighty of the header
    assert payload[81] == 0
    payload = payload[:81] + count + payload[82:]
    headers(node, payload, a_peer())
    assert index.given == chain


def test_a_batch_on_an_already_invalid_parent_is_refused_misbehaving(
    tmp_path: Path,
) -> None:
    """ISS 1233: Core's `bad-prevblk`, which `MaybePunishNodeForBlock` punishes.

    Through the real `BlockIndex`: nothing of the batch is indexed, and no
    `getheaders` goes back for more of a branch this node proved bad.
    """
    chainstate = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    block_index = chainstate.block_index
    victim = generate_random_header_chain(1, RegTest().genesis.hash)
    block_index.add_headers(victim)
    block_index.invalidate(victim[0].hash)

    extension = generate_random_header_chain(2000, victim[0].hash, victim[0].time)
    node = a_data_node(block_index=block_index, status=NodeStatus.SyncingHeaders)
    peer = a_peer()
    with pytest.raises(MisbehavingError, match=r"^bad-prevblk$"):
        headers(node, Headers(extension).serialize(), peer)

    assert extension[0].hash not in block_index.header_dict
    assert not peer.sent
    chainstate.close()


@pytest.mark.parametrize("inbound", [True, False])
def test_headers_punishes_a_cached_invalid_header_from_an_outbound_peer_alone(
    inbound: bool,  # noqa: FBT001
) -> None:
    """ISS 1233: Core's `BLOCK_CACHED_INVALID` costs an outbound peer alone."""
    chain = generate_random_header_chain(2, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=chain[-1].hash)
    node.chainstate.block_index = index
    headers(node, Headers(chain).serialize(), a_peer(inbound=inbound))
    assert index.punish_cached_invalid is not inbound


def test_a_connecting_batch_refused_from_a_kept_peer_answers_the_getheaders(
    tmp_path: Path,
) -> None:
    """ISS 1233: Core clears the request in flight before accepting a header.

    The batch's first header connects and passes `CheckHeadersPoW`, and the
    batch is refused after that, `duplicate-invalid` from an inbound peer,
    who is kept: the `getheaders` in flight is answered all the same.
    """
    chainstate = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    block_index = chainstate.block_index
    chain = generate_random_header_chain(1, RegTest().genesis.hash)
    block_index.add_headers(chain)
    block_index.invalidate(chain[0].hash)
    node = a_data_node(block_index=block_index, status=NodeStatus.SyncingHeaders)
    peer = a_peer(inbound=True)
    node.download_manager.last_getheaders_timestamps[peer.id] = time.time()
    with pytest.raises(BTClibValueError, match=r"^duplicate-invalid$"):
        headers(node, Headers(chain).serialize(), peer)
    assert peer.id not in node.download_manager.last_getheaders_timestamps
    chainstate.close()


def test_a_batch_failing_check_headers_pow_leaves_the_getheaders_in_flight(
    tmp_path: Path,
) -> None:
    """ISS 1233: Core's `CheckHeadersPoW` refuses before the request is cleared.

    The first header connects; the second does not build on it.
    """
    chainstate = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    block_index = chainstate.block_index
    first = generate_random_header_chain(1, RegTest().genesis.hash)
    other = generate_random_header_chain(1, RegTest().genesis.hash)
    node = a_data_node(block_index=block_index, status=NodeStatus.SyncingHeaders)
    peer = a_peer()
    in_flight = time.time()
    node.download_manager.last_getheaders_timestamps[peer.id] = in_flight
    with pytest.raises(MisbehavingError, match="non-continuous headers sequence"):
        headers(node, Headers([*first, *other]).serialize(), peer)
    assert node.download_manager.last_getheaders_timestamps[peer.id] == in_flight
    chainstate.close()


def test_a_refused_batch_is_not_the_end_of_a_sync() -> None:
    """A batch `add_headers` refuses re-raises, not the ordinary end of a sync.

    A batch refused for a bad proof of work is a misbehaving peer, not the
    ordinary end of a sync: the raise reaches handle_p2p, which drops the
    connection instead of this node believing itself caught up.
    btclib-org/btclib-node#75
    """
    # a batch refused for a bad proof of work is a misbehaving peer, not
    # the ordinary end of a sync: the raise reaches handle_p2p, which
    # drops the connection instead of this node believing itself caught
    # up. btclib-org/btclib-node#75
    chain = generate_random_header_chain(2000, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    # a batch that connects: one that does not is asked about again
    # before anything is indexed, as Core's `HandleUnconnectingHeaders` is
    node.chainstate.block_index = FakeHeaderIndex(tip=chain[-1].hash, refuse=True)
    peer = a_peer()
    with pytest.raises(BTClibValueError):
        headers(node, Headers(chain).serialize(), peer)
    assert not peer.sent
    assert node.status == NodeStatus.SyncingHeaders


def test_a_short_batch_means_the_headers_are_synced() -> None:
    """A connecting batch shorter than a full one moves sync to `HeaderSynced`.

    Shorter than `MAX_HEADERS_RESULTS` and still connecting is the peer
    signalling it has nothing more to give.
    """
    chain = generate_random_header_chain(2, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    node.chainstate.block_index = FakeHeaderIndex(tip=chain[-1].hash)
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    assert not peer.sent
    assert node.status == NodeStatus.HeaderSynced


def test_a_short_batch_when_the_headers_are_already_synced_changes_nothing() -> None:
    """A short connecting batch once headers are already synced changes nothing.

    Only `SyncingHeaders` moves to `HeaderSynced`; a batch arriving once the
    node is already past that is not a status change.
    """
    chain = generate_random_header_chain(2, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.BlockSynced)
    node.chainstate.block_index = FakeHeaderIndex(tip=chain[-1].hash)
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    assert not peer.sent
    assert node.status == NodeStatus.BlockSynced


_NO_STOP = b"\x00" * 32
_GENESIS = RegTest().genesis.hash


@pytest.fixture
def an_index(tmp_path: Path) -> Iterator[BlockIndex]:
    """Return a real regtest block index, holding genesis alone."""
    with unstarted_node_context(tmp_path) as real:
        yield real.chainstate.block_index


def activated(block_index: BlockIndex, chain: list[BlockHeader]) -> list[bytes]:
    """Index `chain`, put it on the active chain, and return its hashes."""
    block_index.add_headers(chain)
    for header in chain:
        block_index.add_to_active_chain(header.hash)
    return [header.hash for header in chain]


def answer(
    block_index: BlockIndex,
    locator: list[bytes],
    stop: bytes = _NO_STOP,
    tail: bytes = b"",
) -> tuple[list[bytes] | None, Any]:
    """Send `getheaders`, `tail` past its fields, returning what is answered.

    The hashes answered and the peer, `None` where nothing at all is sent
    back.
    """
    node = a_data_node(block_index=block_index)
    peer = a_peer()
    payload = GetHeaders(PROTOCOL_VERSION, locator, stop).serialize() + tail
    getheaders(node, payload, peer)
    if not peer.sent:
        return None, peer
    (sent,) = peer.sent
    assert isinstance(sent, Headers)
    return [header.hash for header in sent.headers], peer


def test_a_getheaders_is_answered_from_the_active_chain(an_index: BlockIndex) -> None:
    """After the locator's block, up to the tip, the tip being the last sent.

    The headers above the active tip are not sent, however well the
    locator knows them: Core's `GETHEADERS` walks `ActiveChain()`.
    """
    chain = generate_random_header_chain(5, _GENESIS)
    active = activated(an_index, chain[:3])
    an_index.add_headers(chain[3:])

    hashes, peer = answer(an_index, [_GENESIS])
    assert hashes == active
    assert peer.block_availability.best_header_sent == active[-1]

    hashes, peer = answer(an_index, [active[0]])
    assert hashes == active[1:]


def test_a_getheaders_with_octets_past_its_stop_hash_is_answered(
    an_index: BlockIndex,
) -> None:
    """ISS 2097: Core's `GETHEADERS` reads the stop hash, and no further."""
    active = activated(an_index, generate_random_header_chain(3, _GENESIS))
    hashes, _ = answer(an_index, [_GENESIS], tail=b"\x00")
    assert hashes == active


def test_a_locator_above_the_tip_on_its_chain_resolves_to_the_tip(
    an_index: BlockIndex,
) -> None:
    """A descendant of the tip is answered with nothing, the tip sent."""
    chain = generate_random_header_chain(5, _GENESIS)
    active = activated(an_index, chain[:3])
    an_index.add_headers(chain[3:])
    hashes, peer = answer(an_index, [chain[-1].hash])
    assert hashes == []
    assert peer.block_availability.best_header_sent == active[-1]


def test_a_locator_entry_off_the_active_chain_is_passed_over(
    an_index: BlockIndex,
) -> None:
    """Unknown, or on a branch the tip is not on: the next entry answers.

    With no entry left, the answer starts after genesis, as Core's
    `FindForkInGlobalIndex` falls back to it.
    """
    active = activated(an_index, generate_random_header_chain(4, _GENESIS))
    side = generate_random_header_chain(1, _GENESIS)
    an_index.add_headers(side)
    unknown = b"\x11" * 32

    hashes, _ = answer(an_index, [unknown, side[0].hash, active[1]])
    assert hashes == active[2:]
    hashes, _ = answer(an_index, [unknown, side[0].hash])
    assert hashes == active


def test_a_locator_entry_is_placed_off_header_index_or_by_its_own_walk(
    an_index: BlockIndex,
) -> None:
    """Above the tip, an entry descends from it or not, whichever list holds it.

    The best header chain here is a branch the active chain is not on;
    one side branch grows off the active tip and one off genesis.
    """
    active = activated(an_index, generate_random_header_chain(3, _GENESIS))
    best = generate_random_header_chain(10, _GENESIS)
    an_index.add_headers(best)
    assert an_index.header_index[1:] == [header.hash for header in best]
    tip_time = an_index.get_block_info(active[-1]).header.time
    on_tip = generate_random_header_chain(2, active[-1], tip_time)
    off_genesis = generate_random_header_chain(5, _GENESIS)
    an_index.add_headers(on_tip)
    an_index.add_headers(off_genesis)

    assert answer(an_index, [best[-1].hash])[0] == active
    assert answer(an_index, [off_genesis[-1].hash])[0] == active
    hashes, peer = answer(an_index, [on_tip[-1].hash])
    assert hashes == []
    assert peer.block_availability.best_header_sent == active[-1]


class CountingDict(dict[bytes, Any]):
    """A `header_dict` that counts its own lookups by key."""

    reads = 0

    @override
    def __getitem__(self, key: bytes) -> Any:
        """Count the lookup, then answer it."""
        self.reads += 1
        return super().__getitem__(key)


def test_a_locator_s_entries_off_the_chain_are_placed_through_skip_pointers(
    an_index: BlockIndex,
) -> None:
    """Each entry off the active chain costs one `get_ancestor`, not a walk.

    `BlockIndex.get_ancestor` at the tip's height follows skip pointers,
    so a hundred entries up a side branch as long as the chain cost fewer
    lookups between them than five walks of that branch would.
    """
    length = 60
    activated(an_index, generate_random_header_chain(1, _GENESIS))
    an_index.add_headers(generate_random_header_chain(length + 1, _GENESIS))
    side_headers = generate_random_header_chain(length, _GENESIS)
    an_index.add_headers(side_headers)
    side = [header.hash for header in side_headers]
    assert side[-1] not in an_index.header_index_pos
    an_index.header_dict = CountingDict(an_index.header_dict)
    locator = [side[-1]] * 50 + side[::-1][:50]
    hashes, _ = answer(an_index, locator)
    assert hashes == an_index.active_chain[1:]
    assert an_index.header_dict.reads <= 5 * length


def test_a_locator_entry_on_header_index_is_placed_through_skip_pointers(
    an_index: BlockIndex,
) -> None:
    """Its ancestor at the tip's height comes from `BlockIndex.get_ancestor`.

    Skip pointers take it there in a handful of lookups, where the walk
    back through the parents would cost one per header in between.
    """
    chain = generate_random_header_chain(60, _GENESIS)
    active = activated(an_index, chain[:1])
    an_index.add_headers(chain[1:])
    an_index.header_dict = CountingDict(an_index.header_dict)
    hashes, _ = answer(an_index, [chain[-1].hash])
    assert hashes == []
    assert an_index.header_dict.reads <= 5
    assert active == an_index.active_chain[1:]


def test_the_answer_ends_at_the_stop_hash_on_the_way(an_index: BlockIndex) -> None:
    """A stop past the locator ends the answer; one at or below it does not."""
    active = activated(an_index, generate_random_header_chain(5, _GENESIS))

    hashes, peer = answer(an_index, [_GENESIS], active[2])
    assert hashes == active[:3]
    assert peer.block_availability.best_header_sent == active[2]

    hashes, _ = answer(an_index, [active[2]], active[0])
    assert hashes == active[3:]
    hashes, peer = answer(an_index, [active[-1]], active[-1])
    assert hashes == []
    assert peer.block_availability.best_header_sent == active[-1]


def test_the_answer_holds_at_most_max_headers_results(an_index: BlockIndex) -> None:
    """Core's `max_headers_result`, `MAX_HEADERS_RESULTS` by default."""
    active = activated(
        an_index, generate_random_header_chain(MAX_HEADERS_RESULTS + 1, _GENESIS)
    )
    hashes, peer = answer(an_index, [_GENESIS])
    assert hashes == active[:MAX_HEADERS_RESULTS]
    assert peer.block_availability.best_header_sent == active[-2]


def test_below_the_minimum_chain_work_the_answer_is_empty(
    an_index: BlockIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An active chain with less than the minimum chain work sends nothing.

    An empty `headers`, and `best_header_sent` left alone.
    """
    activated(an_index, generate_random_header_chain(2, _GENESIS))
    node = a_data_node(block_index=an_index)
    tip = an_index.active_chain[-1]
    work = an_index.chainwork[tip] + 1
    monkeypatch.setattr(node.config, "minimum_chain_work", work)
    peer = a_peer()
    message = GetHeaders(PROTOCOL_VERSION, [_GENESIS], _NO_STOP).serialize()
    getheaders(node, message, peer)
    (sent,) = peer.sent
    assert not list(sent.headers)
    assert peer.block_availability.best_header_sent is None


def test_an_empty_locator_asks_for_the_stop_header_alone(an_index: BlockIndex) -> None:
    """Answered where it is on the active chain, not at all where unknown.

    Nor where it is a header whose block this node never validated.
    """
    active = activated(an_index, generate_random_header_chain(3, _GENESIS))
    side = generate_random_header_chain(1, _GENESIS)
    an_index.add_headers(side)

    hashes, peer = answer(an_index, [], active[1])
    assert hashes == [active[1]]
    assert peer.block_availability.best_header_sent == active[1]

    assert answer(an_index, [], b"\x11" * 32)[0] is None
    hashes, peer = answer(an_index, [], side[0].hash)
    assert hashes is None
    assert peer.block_availability.best_header_sent is None


@pytest.mark.parametrize(("days", "allowed"), [(29, True), (30, False)])
def test_a_validated_block_off_the_chain_is_served_while_recent(
    an_index: BlockIndex, days: int, *, allowed: bool
) -> None:
    """Less than thirty days older than the best header, by its timestamp.

    Core's `BlockRequestAllowed`, for a block that is not on the active
    chain but was validated, as one a reorg left behind is.
    """
    side = generate_random_header_chain(1, _GENESIS)
    an_index.add_headers(side)
    an_index.set_status(side[0].hash, BlockStatus.valid)
    active = activated(an_index, generate_random_header_chain(1, _GENESIS))
    later = side[0].time + timedelta(days=days)
    an_index.add_headers(generate_random_header_chain(2, active[0], later))

    hashes, _ = answer(an_index, [], side[0].hash)
    assert hashes == ([side[0].hash] if allowed else None)


@pytest.mark.parametrize(("blocks", "allowed"), [(4319, True), (4320, False)])
def test_a_validated_block_off_the_chain_is_served_while_little_work_behind(
    an_index: BlockIndex, blocks: int, *, allowed: bool
) -> None:
    """Less than thirty days of the best header's own work behind it.

    Core's `GetBlockProofEquivalentTime`: here every header carries the
    same work, so it is the blocks between the two times ten minutes.
    """
    side = generate_random_header_chain(1, _GENESIS)
    an_index.add_headers(side)
    an_index.set_status(side[0].hash, BlockStatus.valid)
    an_index.add_headers(generate_random_header_chain(blocks + 1, _GENESIS))

    hashes, _ = answer(an_index, [], side[0].hash)
    assert hashes == ([side[0].hash] if allowed else None)


def a_block_getdata(
    block_index: BlockIndex, block_hash: bytes, *, pruned: bool = False
) -> Any:
    """Ask a node over `block_index` for `block_hash`, held; return the peer."""
    block = a_block()
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    node.config.pruned = pruned
    peer = a_peer()
    items = [Inventory(InventoryType.MSG_WITNESS_BLOCK, block_hash)]
    getdata(node, GetData(items).serialize(), peer)
    return peer


def test_a_stored_block_marked_invalid_is_not_served(an_index: BlockIndex) -> None:
    """ISS 1254: Core's `BlockRequestAllowed`, off the chain and not valid."""
    (header,) = generate_random_header_chain(1, _GENESIS)
    an_index.add_headers([header])
    an_index.invalidate(header.hash)
    peer = a_block_getdata(an_index, header.hash)
    assert not peer.sent
    assert not peer.stopped


@pytest.mark.parametrize(
    ("status", "served"),
    [(BlockStatus.valid, True), (BlockStatus.valid_header, False)],
    ids=["validated", "header-only"],
)
def test_a_block_off_the_chain_is_served_only_where_validated(
    an_index: BlockIndex,
    status: BlockStatus,
    served: bool,  # noqa: FBT001
) -> None:
    """ISS 1254: a recent side block is served once it passed validation."""
    (side,) = generate_random_header_chain(1, _GENESIS)
    an_index.add_headers([side])
    an_index.set_status(side.hash, status)
    activated(an_index, generate_random_header_chain(2, _GENESIS))
    peer = a_block_getdata(an_index, side.hash)
    assert bool(peer.sent) is served


def test_a_pruned_node_ignores_a_deep_side_block_rather_than_disconnecting(
    an_index: BlockIndex,
) -> None:
    """ISS 1254: `BlockRequestAllowed` is asked ahead of the prune threshold."""
    (side,) = generate_random_header_chain(1, _GENESIS)
    an_index.add_headers([side])
    activated(an_index, generate_random_header_chain(MIN_BLOCKS_TO_KEEP + 10, _GENESIS))
    peer = a_block_getdata(an_index, side.hash, pruned=True)
    assert not peer.sent
    assert not peer.stopped


def test_an_empty_headers_batch_asks_for_nothing_more() -> None:
    """An empty `headers` is the peer having nothing to give: nothing is asked.

    Asking again from the same locator would draw the same empty answer, a
    loop between two nodes that both answer every `getheaders`.
    """
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    index = FakeHeaderIndex(tip=None)
    node.chainstate.block_index = index
    peer = a_peer()
    headers(node, Headers([]).serialize(), peer)
    assert not peer.sent
    assert index.given is None
    assert node.status == NodeStatus.SyncingHeaders


def test_an_empty_batch_answers_the_getheaders_in_flight() -> None:
    """Core takes an empty `headers` as the answer to the last `getheaders`."""
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    peer = a_peer()
    node.download_manager.last_getheaders_timestamps[peer.id] = time.time()
    headers(node, Headers([]).serialize(), peer)
    assert peer.id not in node.download_manager.last_getheaders_timestamps


def test_a_full_batch_that_connects_asks_for_the_next_one_at_once() -> None:
    """A connecting batch answers the request in flight, so the next goes out.

    Core's `ProcessHeadersMessage` clears the timestamp for a batch that
    connects before its own `MaybeSendGetHeaders` asks for more.
    """
    chain = generate_random_header_chain(2000, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    node.chainstate.block_index = FakeHeaderIndex(
        tip=chain[-1].hash, header_index_tip=chain[-1].hash
    )
    peer = a_peer()
    manager = node.download_manager
    manager.last_getheaders_timestamps[peer.id] = time.time() - 1
    headers(node, Headers(chain).serialize(), peer)
    (answer,) = peer.sent
    assert isinstance(answer, GetHeaders)


def test_a_short_batch_that_connects_answers_the_getheaders_in_flight() -> None:
    """The end of a sync leaves no request in flight to hold the next one."""
    chain = generate_random_header_chain(2, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    node.chainstate.block_index = FakeHeaderIndex(tip=chain[-1].hash)
    peer = a_peer()
    node.download_manager.last_getheaders_timestamps[peer.id] = time.time()
    headers(node, Headers(chain).serialize(), peer)
    assert peer.id not in node.download_manager.last_getheaders_timestamps


def test_a_batch_that_connects_is_direct_fetched_towards_its_tip() -> None:
    """Core's `ProcessHeadersMessage` ends in `HeadersDirectFetchBlocks`.

    For the highest header of a batch that connected, full or short, and
    not for one that connected to nothing.
    """
    short = generate_random_header_chain(2, RegTest().genesis.hash)
    full = generate_random_header_chain(MAX_HEADERS_RESULTS, RegTest().genesis.hash)
    for chain in (short, full):
        node = a_data_node(status=NodeStatus.SyncingHeaders)
        node.chainstate.block_index = FakeHeaderIndex(tip=chain[-1].hash)
        peer = a_peer()
        headers(node, Headers(chain).serialize(), peer)
        assert node.download_manager.direct_fetches == [(peer.id, chain[-1].hash)]
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    node.chainstate.block_index = FakeHeaderIndex(tip=None)
    headers(node, Headers(short).serialize(), a_peer())
    assert node.download_manager.direct_fetches == []


def test_a_batch_connecting_to_nothing_answers_nothing_in_flight() -> None:
    """Core's `HandleUnconnectingHeaders`: no answer, and no second request.

    A batch connecting to nothing known may be an announcement rather than
    the answer, so the request in flight stays in flight and holds off
    the `getheaders` this batch would otherwise draw.
    """
    chain = generate_random_header_chain(4, RegTest().genesis.hash)
    node = a_data_node(status=NodeStatus.SyncingHeaders)
    node.chainstate.block_index = FakeHeaderIndex(tip=None)
    peer = a_peer()
    in_flight = time.time()
    node.download_manager.last_getheaders_timestamps[peer.id] = in_flight
    headers(node, Headers(chain).serialize(), peer)
    assert not peer.sent
    assert node.download_manager.last_getheaders_timestamps[peer.id] == in_flight


def a_filter_hash(height: int) -> bytes:
    """Return the made-up filter hash the stand-in answers for `height`."""
    return (height + 1).to_bytes(32, "big")


def a_filters_node(
    length: int = 8, *, stale: Mapping[bytes, Any] | Iterable[Any] = ()
) -> Any:
    """Build a node whose chain is `length` blocks, each with a canned filter.

    The filters are made up: what is this node's in BIP157 is which
    blocks a range names and what is refused, and a real filter would
    say nothing about either. `tests/unit/chainstate/filter_index_test.py`
    is where the filters themselves are tested.

    `stale` is blocks the index knows and the active chain does not,
    which is what a peer asking about an abandoned branch looks like --
    each carrying `status=BlockStatus.valid_header` by its own default,
    a stop hash `_block_request_allowed` never serves, since this fake
    models no ancestry for one. `an_index`'s own tests below (real
    `BlockIndex` fixtures) are where a stale stop hash
    `_block_request_allowed` does serve is exercised
    (btclib-org/btclib-node#1476).

    `get_ancestor` answers every height on the active chain by position,
    which is the only ancestry this fake's own happy-path tests ever
    walk: every stop hash they name is itself on `active_chain`.
    """
    active_chain = [(height).to_bytes(32, "big") for height in range(length)]
    header_dict = {
        block_hash: SimpleNamespace(index=height)
        for height, block_hash in enumerate(active_chain)
    }
    header_dict.update(stale)

    def get_ancestor(block_hash: bytes, height: int) -> bytes | None:
        own_height = header_dict[block_hash].index
        return None if height > own_height or height < 0 else active_chain[height]

    filter_index = SimpleNamespace(
        get_filter=lambda h: b"\x01" + h[-1:],
        get_header=lambda h: hash256(h)[::-1],
        get_filter_hash=lambda h: a_filter_hash(int.from_bytes(h, "big")),
    )
    return SimpleNamespace(
        chainstate=SimpleNamespace(
            block_index=SimpleNamespace(
                active_chain=active_chain,
                header_dict=header_dict,
                get_block_info=header_dict.__getitem__,
                get_ancestor=get_ancestor,
            ),
            filter_index=filter_index,
        ),
        # on by default here: `-peerblockfilters` off is what
        # `test_a_getcfilters_is_refused_without_peerblockfilters` and
        # its `get_cfheaders`/`get_cfcheckpt` siblings turn off on
        # purpose (ISS 1395's own "Background").
        config=SimpleNamespace(peerblockfilters=True),
        logger=SimpleNamespace(
            info=lambda *a: None, warning=lambda *a: None, log_debug=lambda *a: None
        ),
        # written by `get_cfilters` only where `advance_cfilters` pauses;
        # empty here for every test that never sets `pause_send`
        pending_cfilters={},
    )


def test_a_filters_node_s_get_ancestor_is_bounded_like_the_real_one() -> None:
    """`None` past a block's own height and below zero, not an index error.

    Mirrors `block_index_test.py`'s own
    `test_get_ancestor_answers_what_the_parent_walk_answers`: no test
    that drives `get_cfilters`/`get_cfheaders`/`get_cfcheckpt` ever asks
    this fake for a height outside a block's own range, since
    `_prepare_filter_request` refuses those before `_ancestor` is ever
    called (btclib-org/btclib-node#1476) -- so the fake's own bound is
    tested here directly instead.
    """
    node = a_filters_node(length=4)
    get_ancestor = node.chainstate.block_index.get_ancestor
    block_hash = node.chainstate.block_index.active_chain[2]
    assert get_ancestor(block_hash, 2) == block_hash
    assert get_ancestor(block_hash, 3) is None
    assert get_ancestor(block_hash, -1) is None


def a_getcfilters(
    node: Any,
    peer: Any,
    start: int,
    stop_height: int,
    filter_type: BlockFilterType = BlockFilterType.BASIC,
) -> None:
    """Drive `get_cfilters` for a height range on `node`'s active chain."""
    stop_hash = node.chainstate.block_index.active_chain[stop_height]
    get_cfilters(node, GetCFilters(filter_type, start, stop_hash).serialize(), peer)


def test_a_range_of_filters_is_answered_one_message_per_block() -> None:
    """A `getcfilters` range gets one `cfilter` per block, in height order.

    "sequentially in order by block height", and the whole range
    including both ends.
    """
    node = a_filters_node()
    peer = a_peer()
    a_getcfilters(node, peer, 2, 5)
    # "sequentially in order by block height", and the whole range
    # including both ends
    assert [msg.block_hash for msg in peer.sent] == [
        h.to_bytes(32, "big") for h in range(2, 6)
    ]
    assert all(isinstance(msg, CFilter) for msg in peer.sent)
    assert all(msg.filter_type == BlockFilterType.BASIC for msg in peer.sent)
    assert [msg.filter_bytes for msg in peer.sent] == [
        b"\x01" + h.to_bytes(32, "big")[-1:] for h in range(2, 6)
    ]


def test_one_block_is_a_range_of_one() -> None:
    """A `getcfilters` naming one block at both ends answers with one filter."""
    node = a_filters_node()
    peer = a_peer()
    a_getcfilters(node, peer, 3, 3)
    (msg,) = peer.sent
    assert msg.block_hash == (3).to_bytes(32, "big")


def test_get_cfilters_pauses_once_the_queue_is_full_and_registers_the_rest() -> None:
    """`get_cfilters` sends nothing while `conn.pause_send` is set.

    Nothing is sent -- the peer was already paused before this request
    arrived -- and every block hash is left on
    `node.pending_cfilters`, keyed by the connection's own id, for
    `p2p.main.resume_cfilters` to pick up later.
    """
    node = a_filters_node(length=8)
    peer = a_peer(pause_send=True)
    a_getcfilters(node, peer, 2, 5)
    assert not peer.sent
    conn, block_hashes = node.pending_cfilters[peer.id]
    assert conn is peer
    assert list(block_hashes) == [h.to_bytes(32, "big") for h in (2, 3, 4, 5)]


def test_a_paused_answer_resumes_once_the_queue_drains() -> None:
    """Calling `advance_cfilters` again once the queue drains finishes it.

    The same call `p2p.main.resume_cfilters` makes on a later pass of
    `Node`'s own loop, driven directly here: what is owed to this module
    is that it picks the paused range up correctly, not the polling
    loop around it, which `tests/unit/p2p/main_test.py` already covers.
    """
    node = a_filters_node(length=8)
    peer = a_peer(pause_send=True)
    a_getcfilters(node, peer, 2, 5)
    assert not peer.sent
    _conn, block_hashes = node.pending_cfilters[peer.id]

    peer.pause_send = False
    assert advance_cfilters(node, peer, block_hashes) is True
    assert not block_hashes
    assert [msg.block_hash for msg in peer.sent] == [
        h.to_bytes(32, "big") for h in range(2, 6)
    ]


def test_get_cfilters_stops_once_the_connection_closes_mid_answer() -> None:
    """`get_cfilters` stops sending once the peer's own connection has closed.

    `conn.status` turns `P2pConnStatus.Closed` partway through the range,
    and nothing further in it is worth serializing.
    """
    node = a_filters_node(length=10)
    peer = a_peer()
    sent = peer.sent

    def send_then_close(msg: Any) -> None:
        sent.append(msg)
        if len(sent) == 3:
            peer.status = P2pConnStatus.Closed

    peer.send = send_then_close
    a_getcfilters(node, peer, 0, 9)
    assert [msg.block_hash for msg in peer.sent] == [
        h.to_bytes(32, "big") for h in range(3)
    ]


def logged_lines(node: Any) -> list[str]:
    """Record every `net` debug line `node.logger` is asked to write."""
    lines: list[str] = []

    def log_debug(category: str, msg: str, *args: object) -> None:
        assert category == "net"
        lines.append(msg % args)

    node.logger.log_debug = log_debug
    return lines


def _stop(height: int) -> bytes:
    """Return the stop hash `a_filters_node` gives `height`, as sent."""
    return height.to_bytes(32, "big")[::-1]


_START = _KEY[:1] + bytes(3)
_FILTER_REFUSALS = [
    pytest.param(
        _KEY[:1] + bytes(4) + _stop(1),
        "peer requested unsupported block filter type, peer=0",
        [str(_KEY[0]), _KEY[:1].hex()],
        id="filter-type",
    ),
    pytest.param(
        bytes(5) + _KEY,
        "peer requested invalid block hash, peer=0",
        [_KEY[::-1]],
        id="stop-hash",
    ),
    pytest.param(
        bytes(1) + _KEY[:4] + _stop(2),
        "peer sent invalid getcfilters/getcfheaders with start height above "
        "stop height 2, peer=0",
        [_KEY[:4], str(int.from_bytes(_KEY[:4], "little"))],
        id="start-height",
    ),
    pytest.param(
        bytes(1) + _START + _stop(_KEY[0] + 1000),
        "peer requested too many cfilters/cfheaders: at most 1000, peer=0",
        [str(_KEY[0]), str(1001)],
        id="too-many",
    ),
]


@pytest.mark.parametrize(("payload", "expected", "fed"), _FILTER_REFUSALS)
def test_a_bip157_refusal_logs_no_field_the_peer_chose(
    payload: bytes, expected: str, fed: list[str | bytes]
) -> None:
    """Each `net` line names the check, never the octets the peer sent.

    `assert_secret_free` reads an exception, so each line is put in one.
    Each field fed is looked for in the spellings the line could print it
    in, a one-octet field not as bytes, whose `repr` can be a character of
    any text.
    """
    node = a_filters_node(length=_KEY[0] + 1001)
    lines = logged_lines(node)
    peer = a_peer()
    get_cfilters(node, payload, peer)
    assert peer.stopped == [True]
    (line,) = lines
    assert_secret_free(ValueError(line), [_KEY, *fed])
    assert line == expected


def without(get: Any, missing: bytes) -> Any:
    """Answer as `get` does, except `None` for `missing`."""
    return lambda h: None if h == missing else get(h)


def test_a_getcfilters_range_with_a_missing_filter_gets_nothing() -> None:
    """A missing filter mid-range sends nothing at all, and keeps the peer.

    Core's `ProcessGetCFilters` looks the whole range up before sending
    (`_log_missing_filters`' own docstring), so the filters before the gap
    are not sent either.
    """
    node = a_filters_node()
    filter_index = node.chainstate.filter_index
    filter_index.get_filter = without(filter_index.get_filter, (4).to_bytes(32, "big"))
    lines = logged_lines(node)
    peer = a_peer()
    a_getcfilters(node, peer, 2, 5)
    assert not peer.sent
    assert not peer.stopped
    assert not node.pending_cfilters
    (line,) = lines
    assert line.startswith("Failed to find block filter in index: "), line


def test_advance_cfilters_refuses_a_filter_gone_mid_answer() -> None:
    """A filter `get_cfilters` found and that is gone later raises.

    A running node removes no filter, so this is the index breaking, not
    a request this node can decline.
    """
    node = a_filters_node()
    node.chainstate.filter_index.get_filter = lambda h: None
    with pytest.raises(ChainstateInconsistencyError, match="no filter for a block"):
        advance_cfilters(node, a_peer(), deque([(2).to_bytes(32, "big")]))


def test_a_filter_type_this_node_does_not_serve_is_not_answered() -> None:
    """A `getcfilters` naming an unserved filter type disconnects the peer.

    BIP158 defines the basic filter and nothing else, so any other code
    is a type no node has; Core's `PrepareBlockFilterRequest`
    disconnects rather than answering (ISS 1477).
    """
    # BIP158 defines the basic filter and nothing else, so any other
    # code is a type no node has; Core's `PrepareBlockFilterRequest`
    # disconnects rather than answering
    node = a_filters_node()
    peer = a_peer()
    a_getcfilters(node, peer, 0, 1, filter_type=cast("BlockFilterType", 1))
    assert not peer.sent
    assert peer.stopped == [True]


def test_peerblockfilters_off_disconnects_for_all_three() -> None:
    """ISS 1395, ISS 1477: `-peerblockfilters` off disconnects all three asks.

    Core's `PrepareBlockFilterRequest` folds `peer.m_our_services &
    NODE_COMPACT_FILTERS` into the same `supported_filter_type` check as
    the filter type itself (`_prepare_filter_request`'s own docstring),
    so a type this node never advertised is refused the same way as one
    BIP157 has no name for -- by disconnecting, matching Core.
    """
    node = a_filters_node()
    node.config.peerblockfilters = False
    peer = a_peer()
    a_getcfilters(node, peer, 0, 1)
    assert not peer.sent
    assert peer.stopped == [True]

    peer = a_peer()
    get_cfheaders(
        node,
        GetCFHeaders(BlockFilterType.BASIC, 0, (1).to_bytes(32, "big")).serialize(),
        peer,
    )
    assert not peer.sent
    assert peer.stopped == [True]

    peer = a_peer()
    get_cfcheckpt(
        node,
        GetCFCheckpt(BlockFilterType.BASIC, (1).to_bytes(32, "big")).serialize(),
        peer,
    )
    assert not peer.sent
    assert peer.stopped == [True]


def test_a_filter_request_with_octets_past_its_stop_hash_is_answered() -> None:
    """ISS 2097: Core's `ProcessGetCF*` read the stop hash, and no further."""
    node = a_filters_node()
    stop_hash = node.chainstate.block_index.active_chain[5]
    basic = BlockFilterType.BASIC
    for callback, request, answered in (
        (get_cfilters, GetCFilters(basic, 2, stop_hash), CFilter),
        (get_cfheaders, GetCFHeaders(basic, 2, stop_hash), CFHeaders),
        (get_cfcheckpt, GetCFCheckpt(basic, stop_hash), CFCheckpt),
    ):
        peer = a_peer()
        callback(node, request.serialize() + b"\x00", peer)
        assert not peer.stopped
        assert peer.sent
        assert all(isinstance(msg, answered) for msg in peer.sent)


def test_a_stop_hash_this_node_never_heard_of_is_not_answered() -> None:
    """A `getcfilters` naming an unknown stop hash disconnects the peer."""
    node = a_filters_node()
    peer = a_peer()
    get_cfilters(
        node, GetCFilters(BlockFilterType.BASIC, 0, b"\x11" * 32).serialize(), peer
    )
    assert not peer.sent
    assert peer.stopped == [True]


def test_a_stop_hash_off_the_active_chain_is_not_answered() -> None:
    """A `getcfilters` naming a never-validated stop hash disconnects the peer.

    A block this node knows and never validated: `_block_request_allowed`
    refuses it the same way Core's `BlockRequestAllowed` does, disconnecting
    as `_prepare_filter_request` does for any block it refuses (ISS 1477).
    A block this node *did* validate and has since reorged away from is
    answered instead, along its own chain rather than the active one --
    `test_a_stale_stop_hash_is_served_from_its_own_chain_not_the_active_one`
    below (ISS 1476).
    """
    stale_hash = b"\x22" * 32
    node = a_filters_node(
        stale={stale_hash: SimpleNamespace(index=3, status=BlockStatus.valid_header)}
    )
    peer = a_peer()
    get_cfilters(
        node, GetCFilters(BlockFilterType.BASIC, 0, stale_hash).serialize(), peer
    )
    assert not peer.sent
    assert peer.stopped == [True]


def test_a_stop_hash_at_a_height_the_chain_has_not_reached_is_not_answered() -> None:
    """A `getcfilters` naming a never-validated stop hash disconnects."""
    node = a_filters_node(
        length=4,
        stale={b"\x33" * 32: SimpleNamespace(index=9, status=BlockStatus.valid_header)},
    )
    peer = a_peer()
    get_cfilters(
        node, GetCFilters(BlockFilterType.BASIC, 0, b"\x33" * 32).serialize(), peer
    )
    assert not peer.sent
    assert peer.stopped == [True]


def a_cfilters_node(block_index: BlockIndex, *, peerblockfilters: bool = True) -> Any:
    """Build a node over a real `block_index`, with a filter index stand-in.

    The filter index answers deterministically from the block hash
    alone -- what these tests are about is which block a request names,
    never what its filter contains;
    `tests/unit/chainstate/filter_index_test.py` is where the filters
    themselves are tested.
    """
    node = a_data_node(block_index=block_index)
    node.config.peerblockfilters = peerblockfilters
    node.chainstate.filter_index = SimpleNamespace(
        get_filter=lambda h: b"\x01" + h[:1],
        get_header=lambda h: hash256(b"header" + h)[::-1],
        get_filter_hash=lambda h: hash256(b"filterhash" + h),
    )
    node.pending_cfilters = {}
    return node


def test_a_stale_stop_hash_is_served_from_its_own_chain_not_the_active_one(
    an_index: BlockIndex,
) -> None:
    """A `getcfilters` naming a validated, reorged-away stop hash is served.

    Core's `BlockRequestAllowed` allows a block off the active chain once
    it passed validation, and `ProcessGetCFilters` resolves the range
    from the stop block's own ancestry rather than from `ActiveChain()`
    -- so a block this node once connected and has since reorged away
    from is answered from its own chain, not the one that replaced it
    (ISS 1476).
    """
    stale = generate_random_header_chain(3, _GENESIS)
    an_index.add_headers(stale)
    for header in stale:
        an_index.set_status(header.hash, BlockStatus.valid)
    # an unrelated sibling chain, off genesis too, that becomes active:
    # its own blocks at heights 1-2 are not `stale`'s, so an answer
    # drawn from `active_chain` at those heights would be wrong, and
    # height 3 does not exist on `active_chain` at all
    activated(an_index, generate_random_header_chain(2, _GENESIS))

    node = a_cfilters_node(an_index)
    peer = a_peer()
    get_cfilters(
        node, GetCFilters(BlockFilterType.BASIC, 0, stale[-1].hash).serialize(), peer
    )
    assert not peer.stopped
    assert [msg.block_hash for msg in peer.sent] == [
        _GENESIS,
        *[header.hash for header in stale],
    ]


def test_a_stale_getcfheaders_is_served_from_its_own_chain(
    an_index: BlockIndex,
) -> None:
    """A `getcfheaders` naming a stale-but-allowed stop hash resolves too."""
    stale = generate_random_header_chain(3, _GENESIS)
    an_index.add_headers(stale)
    for header in stale:
        an_index.set_status(header.hash, BlockStatus.valid)
    activated(an_index, generate_random_header_chain(2, _GENESIS))

    node = a_cfilters_node(an_index)
    peer = a_peer()
    get_cfheaders(
        node,
        GetCFHeaders(BlockFilterType.BASIC, 1, stale[-1].hash).serialize(),
        peer,
    )
    assert not peer.stopped
    (msg,) = peer.sent
    assert isinstance(msg, CFHeaders)
    filter_index = node.chainstate.filter_index
    assert msg.previous_filter_header == filter_index.get_header(_GENESIS)
    assert list(msg.filter_hashes) == [
        filter_index.get_filter_hash(header.hash) for header in stale
    ]


def test_a_stale_getcfcheckpt_is_served_from_its_own_chain(
    an_index: BlockIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `getcfcheckpt` naming a stale-but-allowed stop hash resolves too."""
    monkeypatch.setattr(cb, "CFCHECKPT_INTERVAL", 2)
    stale = generate_random_header_chain(4, _GENESIS)
    an_index.add_headers(stale)
    for header in stale:
        an_index.set_status(header.hash, BlockStatus.valid)
    activated(an_index, generate_random_header_chain(2, _GENESIS))

    node = a_cfilters_node(an_index)
    peer = a_peer()
    get_cfcheckpt(
        node, GetCFCheckpt(BlockFilterType.BASIC, stale[-1].hash).serialize(), peer
    )
    assert not peer.stopped
    (msg,) = peer.sent
    filter_index = node.chainstate.filter_index
    assert list(msg.filter_headers) == [
        filter_index.get_header(stale[1].hash),
        filter_index.get_header(stale[3].hash),
    ]


def test_a_range_that_runs_backwards_is_not_answered() -> None:
    """A range whose start is past its stop disconnects, from either message.

    And the same range asked of getcfheaders, which is the half that can
    tell: an empty range would send no `cfilter` either way, where a
    `cfheaders` of no hashes is a message the peer would have to read --
    Core disconnects before either question is reached (ISS 1477).
    """
    node = a_filters_node()
    peer = a_peer()
    a_getcfilters(node, peer, 5, 2)
    assert not peer.sent
    assert peer.stopped == [True]

    # and the same range asked of getcfheaders, which is the half that
    # can tell: an empty range would send no cfilter either way, where a
    # cfheaders of no hashes is a message the peer would have to read --
    # Core disconnects before either question is reached
    peer = a_peer()
    get_cfheaders(
        node,
        GetCFHeaders(BlockFilterType.BASIC, 5, (2).to_bytes(32, "big")).serialize(),
        peer,
    )
    assert not peer.sent
    assert peer.stopped == [True]


@pytest.mark.parametrize(
    ("ask", "limit"),
    [(get_cfilters, MAX_GETCFILTERS_SIZE), (get_cfheaders, MAX_GETCFHEADERS_SIZE)],
    ids=["getcfilters", "getcfheaders"],
)
def test_a_range_is_bounded_strictly_below_the_limit(ask: Any, limit: int) -> None:
    """A range short of the limit is answered; at the limit it disconnects.

    BIP157 bounds the difference and bounds it strictly, so a range
    whose ends differ by exactly the limit is one block too many, and
    Core disconnects the peer over it (ISS 1477).
    """
    # BIP157 bounds the difference and bounds it strictly, so a range
    # whose ends differ by exactly the limit is one block too many
    node = a_filters_node(length=limit + 2)
    request = GetCFilters if ask is get_cfilters else GetCFHeaders

    peer = a_peer()
    ask(
        node,
        request(BlockFilterType.BASIC, 0, (limit - 1).to_bytes(32, "big")).serialize(),
        peer,
    )
    assert peer.sent
    assert not peer.stopped

    peer = a_peer()
    ask(
        node,
        request(BlockFilterType.BASIC, 0, (limit).to_bytes(32, "big")).serialize(),
        peer,
    )
    assert not peer.sent
    assert peer.stopped == [True]


def test_the_filter_hashes_of_a_range_are_answered_with_the_header_before_it() -> None:
    """A `getcfheaders` answer carries the range's hashes plus one header.

    The header of the block before the range: what the hashes below chain onto,
    and without it a client could check nothing.
    """
    node = a_filters_node()
    peer = a_peer()
    stop_hash = (5).to_bytes(32, "big")
    get_cfheaders(
        node, GetCFHeaders(BlockFilterType.BASIC, 3, stop_hash).serialize(), peer
    )
    (msg,) = peer.sent
    assert isinstance(msg, CFHeaders)
    assert msg.stop_hash == stop_hash
    # the header of the block before the range: what the hashes below
    # chain onto, and without it a client could check nothing
    assert msg.previous_filter_header == hash256((2).to_bytes(32, "big"))[::-1]
    assert list(msg.filter_hashes) == [a_filter_hash(h) for h in range(3, 6)]


def test_a_range_that_starts_at_the_genesis_block_has_no_header_before_it() -> None:
    """A `getcfheaders` range at genesis answers thirty-two zero octets.

    BIP157 defines the header before the genesis block's filter as thirty-two
    zero octets, and there is no block to read one off.
    """
    node = a_filters_node()
    peer = a_peer()
    get_cfheaders(
        node,
        GetCFHeaders(BlockFilterType.BASIC, 0, (2).to_bytes(32, "big")).serialize(),
        peer,
    )
    (msg,) = peer.sent
    # BIP157 defines the header before the genesis block's filter as
    # thirty-two zero octets, and there is no block to read one off
    assert msg.previous_filter_header == b"\x00" * 32
    assert list(msg.filter_hashes) == [a_filter_hash(h) for h in range(3)]


def test_a_getcfheaders_this_node_cannot_answer_is_not_answered() -> None:
    """A `getcfheaders` naming an unknown stop hash disconnects the peer."""
    node = a_filters_node()
    peer = a_peer()
    get_cfheaders(
        node, GetCFHeaders(BlockFilterType.BASIC, 0, b"\x11" * 32).serialize(), peer
    )
    assert not peer.sent
    assert peer.stopped == [True]


def test_a_getcfheaders_missing_the_header_before_the_range_gets_nothing() -> None:
    """A missing filter header before the range sends nothing, peer kept."""
    node = a_filters_node()
    node.chainstate.filter_index.get_header = lambda h: None
    lines = logged_lines(node)
    peer = a_peer()
    get_cfheaders(
        node,
        GetCFHeaders(BlockFilterType.BASIC, 3, (5).to_bytes(32, "big")).serialize(),
        peer,
    )
    assert not peer.sent
    assert not peer.stopped
    assert lines == [
        (
            "Failed to find block filter header in index: filter_type=basic, "
            f"block_hash={(2).to_bytes(32, 'big').hex()}"
        )
    ]


def test_a_getcfheaders_range_with_a_missing_filter_hash_gets_nothing() -> None:
    """A missing filter hash in the range sends nothing, and keeps the peer."""
    node = a_filters_node()
    filter_index = node.chainstate.filter_index
    filter_index.get_filter_hash = without(
        filter_index.get_filter_hash, (1).to_bytes(32, "big")
    )
    lines = logged_lines(node)
    peer = a_peer()
    get_cfheaders(
        node,
        GetCFHeaders(BlockFilterType.BASIC, 0, (2).to_bytes(32, "big")).serialize(),
        peer,
    )
    assert not peer.sent
    assert not peer.stopped
    (line,) = lines
    assert line.startswith("Failed to find block filter hashes in index: "), line


def test_the_checkpoints_are_every_thousandth_block_and_not_the_first() -> None:
    """`getcfcheckpt` answers with the header at every interval to the stop.

    "a multiple of 1,000 greater than 0": the genesis block is not a checkpoint,
    and the stop block is one only if it falls on the interval itself.
    """
    node = a_filters_node(length=2 * CFCHECKPT_INTERVAL + 3)
    peer = a_peer()
    stop_height = 2 * CFCHECKPT_INTERVAL + 1
    stop_hash = stop_height.to_bytes(32, "big")
    get_cfcheckpt(
        node, GetCFCheckpt(BlockFilterType.BASIC, stop_hash).serialize(), peer
    )
    (msg,) = peer.sent
    assert isinstance(msg, CFCheckpt)
    assert msg.stop_hash == stop_hash
    # "a multiple of 1,000 greater than 0": the genesis block is not a
    # checkpoint, and the stop block is one only if it falls on the
    # interval itself
    assert list(msg.filter_headers) == [
        hash256(height.to_bytes(32, "big"))[::-1]
        for height in (CFCHECKPT_INTERVAL, 2 * CFCHECKPT_INTERVAL)
    ]


def test_the_stop_block_is_a_checkpoint_when_its_own_height_is_one() -> None:
    """A stop block whose height falls on the interval is itself a checkpoint.

    The boundary the rule is most specific about: "each block ... where the
    block height is a multiple of 1,000 greater than 0" includes the block the
    range terminates at, when that is what its height is.
    """
    # the boundary the rule is most specific about: "each block ... where
    # the block height is a multiple of 1,000 greater than 0" includes
    # the block the range terminates at, when that is what its height is
    node = a_filters_node(length=CFCHECKPT_INTERVAL + 1)
    peer = a_peer()
    stop_hash = CFCHECKPT_INTERVAL.to_bytes(32, "big")
    get_cfcheckpt(
        node, GetCFCheckpt(BlockFilterType.BASIC, stop_hash).serialize(), peer
    )
    (msg,) = peer.sent
    assert list(msg.filter_headers) == [hash256(stop_hash)[::-1]]


def test_a_chain_shorter_than_the_interval_has_no_checkpoints() -> None:
    """A chain shorter than the interval answers with an empty message.

    An answer, and an empty one: a client that asked has been told there is
    nothing to check against, which is not the same as having been ignored.
    """
    node = a_filters_node(length=8)
    peer = a_peer()
    get_cfcheckpt(
        node,
        GetCFCheckpt(BlockFilterType.BASIC, (7).to_bytes(32, "big")).serialize(),
        peer,
    )
    (msg,) = peer.sent
    # an answer, and an empty one: a client that asked has been told
    # there is nothing to check against, which is not the same as
    # having been ignored
    assert not msg.filter_headers


def test_a_getcfcheckpt_missing_a_checkpoint_header_gets_nothing() -> None:
    """A missing filter header at a checkpoint sends nothing, peer kept."""
    node = a_filters_node(length=CFCHECKPT_INTERVAL + 1)
    node.chainstate.filter_index.get_header = lambda h: None
    lines = logged_lines(node)
    peer = a_peer()
    stop_hash = CFCHECKPT_INTERVAL.to_bytes(32, "big")
    get_cfcheckpt(
        node, GetCFCheckpt(BlockFilterType.BASIC, stop_hash).serialize(), peer
    )
    assert not peer.sent
    assert not peer.stopped
    assert lines == [
        (
            "Failed to find block filter header in index: filter_type=basic, "
            f"block_hash={stop_hash.hex()}"
        )
    ]


def test_a_getcfcheckpt_this_node_cannot_answer_is_not_answered() -> None:
    """A `getcfcheckpt` this node cannot answer for any reason disconnects.

    Three different reasons in one test: a stop hash never heard of, one
    never validated, and a filter type nobody serves -- Core disconnects
    for each of them (ISS 1477).
    """
    node = a_filters_node(
        length=4,
        stale={b"\x44" * 32: SimpleNamespace(index=2, status=BlockStatus.valid_header)},
    )
    for stop_hash, filter_type in (
        (b"\x11" * 32, BlockFilterType.BASIC),  # never heard of
        (b"\x44" * 32, BlockFilterType.BASIC),  # never validated
        ((1).to_bytes(32, "big"), 1),  # a filter type nobody serves
    ):
        peer = a_peer()
        get_cfcheckpt(node, GetCFCheckpt(filter_type, stop_hash).serialize(), peer)
        assert not peer.sent, stop_hash.hex()
        assert peer.stopped == [True], stop_hash.hex()


def test_a_headers_batch_is_a_block_the_peer_has(tmp_path: Path) -> None:
    """A batch that connects makes its last header the peer's best known.

    One that connects to nothing leaves its last header as the unknown
    block the peer has: Core's `UpdatePeerStateForReceivedHeaders` and
    `HandleUnconnectingHeaders` (btclib-org/btclib-node#1105).
    """
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    with unstarted_node_context(tmp_path) as real:
        node = a_data_node(block_index=real.chainstate.block_index)
        peer = a_peer()
        headers(node, Headers(chain[1:]).serialize(), peer)
        assert peer.block_availability == BlockAvailability(last_unknown=chain[-1].hash)
        headers(node, Headers(chain[:1]).serialize(), peer)
        assert peer.block_availability == BlockAvailability(
            best_known=chain[0].hash, last_unknown=chain[-1].hash
        )
        headers(node, Headers(chain[1:]).serialize(), peer)
        assert peer.block_availability == BlockAvailability(best_known=chain[-1].hash)


@pytest.mark.parametrize("automatic", [True, False], ids=["drawn", "not-drawn"])
def test_a_batch_reaching_the_tip_protects_a_drawn_peer(
    tmp_path: Path, *, automatic: bool
) -> None:
    """ISS 1154: Core's `UpdatePeerStateForReceivedHeaders` protection."""
    chain = generate_random_header_chain(2, RegTest().genesis.hash)
    with unstarted_node_context(tmp_path) as real:
        node = a_data_node(block_index=real.chainstate.block_index)
        peer = a_peer(automatic=automatic, status=P2pConnStatus.Connected)
        node.p2p_manager.connections = {peer.id: peer}
        headers(node, Headers(chain).serialize(), peer)
        assert peer.chain_sync.protect is automatic


def _work_of(tmp_path: Path, chain: list[BlockHeader]) -> int:
    """Return the chain work of `chain`'s last header, indexed on its own."""
    with unstarted_node_context(tmp_path / "measure") as other:
        other.chainstate.block_index.add_headers(chain)
        return other.chainstate.block_index.chainwork[chain[-1].hash]


@pytest.mark.parametrize(
    ("on_the_active_chain", "dropped"),
    [(True, True), (False, False)],
    ids=["active-chain", "stale-fork"],
)
def test_a_known_batch_off_the_best_header_chain_is_checked_on_the_active_one(
    tmp_path: Path, *, on_the_active_chain: bool, dropped: bool
) -> None:
    """ISS 1230: Core's `IsAncestorOfBestHeaderOrTip` asks two chains.

    A batch ending on a fork the best header left behind is checked where
    the active chain holds it, and is otherwise one Core's anti-DoS check
    hands to `TryLowWorkHeadersSync`, which the insufficient-work check
    never sees.
    """
    fork = generate_random_header_chain(1, RegTest().genesis.hash)
    best = generate_random_header_chain(2, RegTest().genesis.hash)
    with unstarted_node_context(tmp_path) as real:
        block_index = real.chainstate.block_index
        block_index.add_headers(fork)
        block_index.add_headers(best)
        assert fork[0].hash not in block_index.header_index_pos
        if on_the_active_chain:
            # the tip on a fork below the best header, as a block
            # download behind a heavier headers chain leaves it
            block_index.active_chain.append(fork[0].hash)
        node = a_data_node(block_index=block_index, is_initial_block_download=True)
        a_minimum_chain_work(node, _work_of(tmp_path, best) + 1)
        peer = a_peer(automatic=True, status=P2pConnStatus.Connected)
        node.p2p_manager.connections = {peer.id: peer}
        headers(node, Headers(fork).serialize(), peer)
        assert bool(peer.stopped) is dropped


def a_minimum_chain_work(node: Any, work: int) -> None:
    """Give `node` a `minimum_chain_work` of `work`, not 0."""
    node.config.minimum_chain_work = work


@pytest.mark.parametrize(
    ("ibd", "automatic", "extra_work", "known", "full", "dropped"),
    [
        (True, True, 1, True, False, True),
        (False, True, 1, True, False, False),
        (True, False, 1, True, False, False),
        (True, True, 0, True, False, False),
        (True, True, 1, False, False, False),
        (True, True, 1, True, True, False),
    ],
    ids=["dropped", "synced", "not-drawn", "enough-work", "new", "full"],
)
def test_a_drawn_peer_whose_chain_lacks_the_minimum_work_is_dropped_in_ibd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ibd: bool,
    automatic: bool,
    extra_work: int,
    known: bool,
    full: bool,
    dropped: bool,
) -> None:
    """ISS 1230: Core's check for insufficient work in initial block download.

    `UpdatePeerStateForReceivedHeaders` drops an outbound peer whose best
    known block has less than the minimum chain work. It does so after a
    batch that is not full, and one that its anti-DoS check let through,
    which for such a chain means a batch this node already had. A dropped
    peer is not protected, and a batch the anti-DoS check keeps out
    reaches neither step (ISS 1246).
    """
    chain = generate_random_header_chain(2, RegTest().genesis.hash)
    with unstarted_node_context(tmp_path) as real:
        block_index = real.chainstate.block_index
        if known:
            block_index.add_headers(chain)
        node = a_data_node(block_index=block_index, is_initial_block_download=ibd)
        a_minimum_chain_work(node, _work_of(tmp_path, chain) + extra_work)
        if full:
            monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", len(chain))
        peer = a_peer(automatic=automatic, status=P2pConnStatus.Connected)
        node.p2p_manager.connections = {peer.id: peer}
        headers(node, Headers(chain).serialize(), peer)
        assert bool(peer.stopped) is dropped
        assert peer.chain_sync.protect is (automatic and not dropped and known)


def test_every_block_announced_is_one_the_peer_has() -> None:
    """Each block of an `inv` updates what the peer has, a transaction not.

    Core's `INV` handler calls `UpdateBlockAvailability` on every block,
    known or not (btclib-org/btclib-node#1160).
    """
    node = a_data_node(block_index=an_inv_index())
    peer = a_peer()
    unknown = b"\x44" * 32
    items = [
        Inventory(InventoryType.MSG_BLOCK, _HELD),
        Inventory(InventoryType.MSG_WTX, b"\x55" * 32),
        Inventory(InventoryType.MSG_BLOCK, unknown),
    ]
    inv(node, Inv(items).serialize(), peer)
    assert peer.block_availability == BlockAvailability(
        best_known=_HELD, last_unknown=unknown
    )


# One entry of each vector Core bounds: an `inv`/`getdata` item, an `addr`
# entry and an `addrv2` one, each for `1.2.3.4:8333`.
_AN_INV_ITEM = (1).to_bytes(4, "little") + b"\x11" * 32
_AN_ADDR_ENTRY = (
    bytes(4) + bytes(8) + bytes(10) + b"\xff\xff" + bytes([1, 2, 3, 4]) + b"\x20\x8d"
)
_AN_ADDRV2_ENTRY = bytes(4) + b"\x00" + b"\x01\x04" + bytes([1, 2, 3, 4]) + b"\x20\x8d"
_BOUNDED = [
    pytest.param(inv, MAX_INV_SZ, _AN_INV_ITEM, id="inv"),
    pytest.param(getdata, MAX_INV_SZ, _AN_INV_ITEM, id="getdata"),
    pytest.param(addr, MAX_ADDR_TO_SEND, _AN_ADDR_ENTRY, id="addr"),
    pytest.param(addrv2, MAX_ADDR_TO_SEND, _AN_ADDRV2_ENTRY, id="addrv2"),
]


@pytest.mark.parametrize(("callback", "bound", "entry"), _BOUNDED)
def test_a_vector_past_cores_bound_is_misbehaving(
    callback: Any, bound: int, entry: bytes
) -> None:
    """ISS 1170: Core calls `Misbehaving` for a vector past its bound.

    One entry fewer is the control: it is read, where btclib's own
    parser would refuse the one past the bound as it refuses a payload
    that does not parse.
    """
    payload = var_int.serialize(bound + 1) + entry * (bound + 1)
    with pytest.raises(MisbehavingError, match="message size past its bound"):
        callback(a_data_node(), payload, a_peer())
    assert _parsed_at_the_bound(callback, bound, entry)


def _parsed_at_the_bound(callback: Any, bound: int, entry: bytes) -> bool:
    """Whether `callback`'s own parse reads a vector exactly at `bound`."""
    parser = {inv: Inv, getdata: GetData}.get(callback)
    payload = var_int.serialize(bound) + entry * bound
    if parser is not None:
        return len(parser.parse(payload).items) == bound
    codec = Addr if callback is addr else AddrV2
    return len(codec.parse(BytesIO(payload)).addresses) == bound


@pytest.mark.parametrize(("callback", "bound", "entry"), _BOUNDED)
def test_a_vector_too_short_for_its_count_is_only_a_parse_failure(
    callback: Any, bound: int, entry: bytes
) -> None:
    """ISS 1170: Core throws reading such a vector, and only logs that.

    The count passes the bound, and the payload holds one entry fewer
    than the bound: Core's read of the vector throws before its size is
    compared, so the refusal is not a `MisbehavingError`.
    """
    payload = var_int.serialize(bound + 1) + entry * (bound - 1)
    with pytest.raises(BTClibValueError) as refused:
        callback(a_data_node(), payload, a_peer())
    assert not isinstance(refused.value, MisbehavingError)


def test_a_headers_count_past_the_bound_is_misbehaving_on_its_own() -> None:
    """ISS 1170: Core reads the count of a `headers` and compares it first.

    No header follows it, and it is still `Misbehaving`; the bound
    itself is the control, left to btclib's parse of the missing headers.
    """
    with pytest.raises(MisbehavingError, match="headers message size past its bound"):
        headers(a_data_node(), var_int.serialize(MAX_HEADERS_RESULTS + 1), a_peer())
    with pytest.raises(BTClibValueError) as refused:
        headers(a_data_node(), var_int.serialize(MAX_HEADERS_RESULTS), a_peer())
    assert not isinstance(refused.value, MisbehavingError)


def test_a_count_past_the_bound_is_refused_without_its_octets() -> None:
    """The refusal names the message, never the count the peer wrote.

    A `headers` count needs no entry behind it, so the octets of a
    CompactSize, up to the largest btclib reads, can be the key's. The
    count, in decimal, is looked for as a secret of its own.
    """
    fed = _KEY[:3] + bytes(1)
    count = int.from_bytes(fed, "little")
    with pytest.raises(MisbehavingError) as refusal:
        headers(a_data_node(), b"\xfe" + fed, a_peer())
    assert list(chained(refusal.value)) == [refusal.value]
    assert_secret_free(refusal.value, [_KEY, fed, str(count)])
    assert str(refusal.value) == "headers message size past its bound"


@pytest.mark.parametrize(
    ("count", "dropped"), [(MAX_LOCATOR_SZ + 1, True), (MAX_LOCATOR_SZ, False)]
)
def test_a_getheaders_locator_past_the_bound_drops_the_peer(
    an_index: BlockIndex, count: int, *, dropped: bool
) -> None:
    """ISS 1170: Core disconnects for a locator past `MAX_LOCATOR_SZ`.

    It does not call `Misbehaving`, so nothing is raised; the bound
    itself is the control, and is answered.
    """
    node = a_data_node(block_index=an_index)
    peer = a_peer()
    payload = (
        PROTOCOL_VERSION.to_bytes(4, "little")
        + var_int.serialize(count)
        + b"\x11" * 32 * count
        + b"\x00" * 32
    )
    getheaders(node, payload, peer)
    assert bool(peer.stopped) is dropped
    assert bool(peer.sent) is not dropped


def ask_getblocks(
    node: Any, locator: list[bytes], stop: bytes = _NO_STOP, tail: bytes = b""
) -> tuple[list[bytes], Any]:
    """Send `getblocks`, `tail` past its fields, returning the hashes answered.

    The block hashes of the `inv` answered, and the peer.
    """
    peer = a_peer()
    payload = GetBlocks(PROTOCOL_VERSION, locator, stop).serialize() + tail
    getblocks(node, payload, peer)
    hashes = []
    for sent in peer.sent:
        assert isinstance(sent, Inv)
        assert {item.type_code for item in sent.items} == {InventoryType.MSG_BLOCK}
        hashes += [item.hash for item in sent.items]
    return hashes, peer


@pytest.mark.parametrize(
    ("count", "dropped"), [(MAX_LOCATOR_SZ + 1, True), (MAX_LOCATOR_SZ, False)]
)
def test_a_getblocks_locator_past_the_bound_drops_the_peer(
    an_index: BlockIndex, count: int, *, dropped: bool
) -> None:
    """ISS 1385: Core disconnects for a locator past `MAX_LOCATOR_SZ`.

    The bound itself is the control, and is answered.
    """
    activated(an_index, generate_random_header_chain(3, _GENESIS))
    node = a_data_node(block_index=an_index)
    peer = a_peer()
    payload = (
        PROTOCOL_VERSION.to_bytes(4, "little")
        + var_int.serialize(count)
        + b"\x11" * 32 * count
        + b"\x00" * 32
    )
    getblocks(node, payload, peer)
    assert bool(peer.stopped) is dropped
    assert bool(peer.sent) is not dropped


def test_a_getblocks_is_dispatched_to_its_callback() -> None:
    """ISS 1385: `handle_p2p` runs only what the `callbacks` table names."""
    assert cb.callbacks["getblocks"] is getblocks


def test_a_getblocks_whose_activation_fails_stops_the_node(
    an_index: BlockIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1385: a failure activating the best chain stops `Node`, unswallowed.

    The shape `rpc.callbacks._activate_and_answer` gives its
    `update_chain` call: `terminate_flag` is set first, then the error is
    raised.
    """
    activated(an_index, generate_random_header_chain(3, _GENESIS))
    node = a_data_node(block_index=an_index)
    node.terminate_flag = threading.Event()

    def boom(_node: object) -> None:
        err_msg = "boom"
        raise OSError(err_msg)

    monkeypatch.setattr(cb, "activate_best_chain", boom)

    with pytest.raises(OSError, match="boom"):
        ask_getblocks(node, [_GENESIS])
    assert node.terminate_flag.is_set()


def test_a_getblocks_is_answered_with_an_inv_after_the_fork(
    an_index: BlockIndex,
) -> None:
    """ISS 1385: the active chain after the locator's block, to the tip."""
    active = activated(an_index, generate_random_header_chain(5, _GENESIS))
    node = a_data_node(block_index=an_index)
    assert ask_getblocks(node, [_GENESIS])[0] == active
    assert ask_getblocks(node, [b"\x11" * 32, active[1]])[0] == active[2:]
    hashes, peer = ask_getblocks(node, [active[-1]])
    assert hashes == []
    assert not peer.sent


def test_a_getblocks_with_octets_past_its_stop_hash_is_answered(
    an_index: BlockIndex,
) -> None:
    """ISS 2097: Core's `GETBLOCKS` reads the stop hash, and no further."""
    active = activated(an_index, generate_random_header_chain(3, _GENESIS))
    node = a_data_node(block_index=an_index)
    assert ask_getblocks(node, [_GENESIS], tail=b"\x00")[0] == active


def test_a_getblocks_stops_before_its_hash_stop(an_index: BlockIndex) -> None:
    """ISS 1385: the stop block itself is not sent, as in Core."""
    active = activated(an_index, generate_random_header_chain(5, _GENESIS))
    node = a_data_node(block_index=an_index)
    assert ask_getblocks(node, [_GENESIS], active[3])[0] == active[:3]


def test_a_getblocks_cut_at_the_limit_is_continued_by_the_getdata_of_its_last(
    an_index: BlockIndex,
) -> None:
    """ISS 1385: 500 blocks, then an `inv` of the tip after the last."""
    active = activated(an_index, generate_random_header_chain(502, _GENESIS))
    body = a_block().transactions
    store = a_store_of(
        *(
            Block(an_index.header_dict[held].header, body, check_validity=False)
            for held in (active[0], active[499])
        )
    )
    node = a_data_node(block_index=an_index, block_db=store)
    hashes, peer = ask_getblocks(node, [_GENESIS])
    assert hashes == active[:500]
    assert peer.continuation_block == active[499]

    peer.sent.clear()
    getdata(
        node, GetData([Inventory(InventoryType.MSG_BLOCK, active[0])]).serialize(), peer
    )
    assert [type(sent) for sent in peer.sent] == [RawBlock]
    peer.sent.clear()
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_BLOCK, active[499])]).serialize(),
        peer,
    )
    assert [type(sent) for sent in peer.sent] == [RawBlock, Inv]
    assert peer.sent[1].items == (Inventory(InventoryType.MSG_BLOCK, active[-1]),)
    assert peer.continuation_block is None


def test_a_block_with_no_data_gets_no_continuation_inv(an_index: BlockIndex) -> None:
    """ISS 1385: a block with no data returns before the continuation."""
    active = activated(an_index, generate_random_header_chain(502, _GENESIS))
    node = a_data_node(block_index=an_index, block_db=a_block_store(None))
    _, peer = ask_getblocks(node, [_GENESIS])
    peer.sent.clear()
    getdata(
        node,
        GetData([Inventory(InventoryType.MSG_BLOCK, active[499])]).serialize(),
        peer,
    )
    assert not peer.sent
    assert peer.continuation_block == active[499]


def test_a_getblocks_within_the_limit_sets_no_continuation(
    an_index: BlockIndex,
) -> None:
    """ISS 1385: only an answer cut at 500 blocks leaves the peer's mark."""
    activated(an_index, generate_random_header_chain(500, _GENESIS))
    node = a_data_node(block_index=an_index)
    hashes, peer = ask_getblocks(node, [_GENESIS])
    assert peer.continuation_block == hashes[-1]
    hashes, peer = ask_getblocks(node, [hashes[0]])
    assert len(hashes) == 499
    assert peer.continuation_block is None


def test_a_pruned_node_stops_a_getblocks_at_a_block_it_cannot_keep(
    an_index: BlockIndex,
) -> None:
    """ISS 1385: no block without data, none deeper than Core's likely window.

    `MIN_BLOCKS_TO_KEEP` less an hour of regtest blocks (6) is 282 behind
    the tip of 300; heights 18 and below are not announced.
    """
    active = activated(an_index, generate_random_header_chain(300, _GENESIS))
    for block_hash in active:
        an_index.set_downloaded(block_hash)
    node = a_data_node(block_index=an_index)
    assert ask_getblocks(node, [_GENESIS])[0] == active

    node.config.pruned = True
    assert ask_getblocks(node, [_GENESIS])[0] == []
    assert ask_getblocks(node, [active[16]])[0] == []
    assert ask_getblocks(node, [active[17]])[0] == active[18:]

    an_index.set_downloaded(active[-3], downloaded=False)
    assert ask_getblocks(node, [active[-10]])[0] == active[-9:-3]


def test_a_block_that_does_not_parse_is_only_a_parse_failure() -> None:
    """ISS 1170: Core only logs a `block` whose payload throws."""
    with pytest.raises(BTClibValueError) as refused:
        block_callback(a_data_node(), b"\x00" * 10, a_peer())
    assert not isinstance(refused.value, MisbehavingError)


def _an_addrv2_entry(network: int, address: bytes, services: bytes = b"\x00") -> bytes:
    """Return one `addrv2` entry's octets, time and port zero."""
    return (
        bytes(4)
        + services
        + bytes([network])
        + var_int.serialize(len(address))
        + address
        + bytes(2)
    )


_ADDRV2_ENTRIES = [
    pytest.param(_an_addrv2_entry(1, bytes(4)), id="ipv4"),
    pytest.param(_an_addrv2_entry(2, bytes(16)), id="ipv6"),
    pytest.param(_an_addrv2_entry(4, bytes(32)), id="torv3"),
    pytest.param(_an_addrv2_entry(1, bytes(5)), id="ipv4-wrong-length"),
    pytest.param(_an_addrv2_entry(8, b""), id="unknown-network-empty"),
    pytest.param(_an_addrv2_entry(8, bytes(512)), id="unknown-network-at-the-cap"),
    pytest.param(_an_addrv2_entry(8, bytes(513)), id="unknown-network-past-the-cap"),
    pytest.param(
        _an_addrv2_entry(1, bytes(4), b"\xfd\x01\x00"), id="services-not-canonical"
    ),
    pytest.param(
        _an_addrv2_entry(1, bytes(4), b"\xfd\x00\x01"), id="services-canonical-wide"
    ),
    pytest.param(_an_addrv2_entry(1, bytes(4))[:-1], id="short"),
    pytest.param(bytes(4) + b"\xfd\xff", id="services-cut-short"),
    pytest.param(bytes(4) + b"\x00\x08" + b"\xfd\xff", id="address-length-cut-short"),
    pytest.param(b"", id="empty"),
]


@pytest.mark.parametrize("entry", _ADDRV2_ENTRIES)
def test_an_addrv2_entry_is_skipped_where_btclib_reads_it(entry: bytes) -> None:
    """ISS 1170: the skip by length fields answers as `NetworkAddressV2.parse`.

    The walk counting an `addrv2` past its bound builds no entry, so it
    is compared with btclib's own parse, entry by entry, on what each
    reads and where each stops.
    """
    stream = BytesIO(entry)
    try:
        NetworkAddressV2.parse(stream)
    except BTClibValueError:
        expected = -1
    else:
        expected = stream.tell()
    assert cb._skip_addrv2_entry(entry, 0) == expected


def test_an_addrv2_count_past_what_the_payload_could_hold_decides_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1170: a count no payload of this size could hold is not walked.

    The octets after the count are fewer than the nine each entry takes
    at the least, so the count answers alone and no entry is skipped;
    the same octets under a count they can hold is the control, walked
    whole.
    """
    skipped: list[int] = []
    skip = cb._skip_addrv2_entry

    def recorded(msg: bytes, pos: int) -> int:
        skipped.append(pos)
        return skip(msg, pos)

    monkeypatch.setattr(cb, "_skip_addrv2_entry", recorded)
    entry = _an_addrv2_entry(8, b"")
    assert len(entry) == 9
    payload = entry * 1001
    assert cb._addrv2_count_past(var_int.serialize(1002) + payload, 1000) == 0
    assert not skipped
    assert cb._addrv2_count_past(var_int.serialize(1001) + payload, 1000) == 1001
    assert len(skipped) == 1001


@pytest.mark.parametrize(("block_relay", "wanted"), [(True, False), (False, True)])
def test_a_block_relay_only_peer_is_relayed_no_transaction(
    *, block_relay: bool, wanted: bool
) -> None:
    """ISS 1095: Core builds no `TxRelay` for a block-relay-only peer.

    Whatever its `version` asked for: `relay_tx` is what announcements
    and a transaction `getdata` read.
    """
    peer = a_peer(block_relay=block_relay, automatic=True)
    version(a_handshake_node(), a_version(relay=True), peer)
    assert peer.relay_tx is wanted


@pytest.mark.parametrize("block_relay", [True, False])
def test_a_block_relay_only_peer_is_asked_for_no_addresses_but_recorded(
    *, block_relay: bool
) -> None:
    """ISS 1095, ISS 1226: no `getaddr` to it, and its address moved to tried.

    `SetupAddressRelay` refuses a block-relay-only peer, at its `version`,
    and Core's `AddrMan::Good` runs for it all the same, leaving the
    time of the address alone, so that recording it advertises nothing.
    A full-relay peer, the control, is asked and recorded alike.
    """
    heard = int(time.time()) - 3 * 24 * 3600
    dialled = peer_address("1.2.3.4", 18444, timestamp=heard)
    peer = a_peer(
        inbound=False, automatic=True, block_relay=block_relay, address=dialled
    )
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    # gossiped first: `add_active_address` records a known endpoint alone
    peer_db.add_addresses([dialled], time_penalty=0)
    node = a_handshake_node(peer_db=peer_db)
    version(node, a_version(), peer)
    assert ("GetAddr" in commands(peer)) is not block_relay
    assert peer.addr_relay_enabled is not block_relay
    assert peer.addr_token_bucket == (1.0 if block_relay else 1.0 + MAX_ADDR_TO_SEND)
    verack(node, b"", peer)
    assert peer.status == P2pConnStatus.Connected
    (recorded,) = peer_db.active_addresses
    assert endpoint_key(recorded) == endpoint_key(dialled)
    (known,) = peer_db.addresses
    assert known.timestamp == heard


@pytest.mark.parametrize(
    ("kind", "ignored"),
    [("block_relay", True), ("feeler", True), ("automatic", False)],
)
def test_gossip_from_a_block_relay_only_peer_or_a_feeler_is_ignored_once_parsed(
    *, kind: str, ignored: bool
) -> None:
    """ISS 1095, ISS 1770: their `addr` and `addrv2` are parsed, then dropped.

    Core parses them and ignores them ahead of its `MAX_ADDR_TO_SEND`
    check, `SetupAddressRelay` refusing both kinds, so a payload that
    does not parse is refused as from any peer, and one past the bound
    is no `MisbehavingError`, where the control's, a full-relay peer's,
    is.
    """
    given = [a_gossiped_address("1.2.3.4")]
    for callback, message, entry in (
        (addr, Addr([addr_entry(address) for address in given]), _AN_ADDR_ENTRY),
        (addrv2, AddrV2(given), _AN_ADDRV2_ENTRY),
    ):
        peer_db = PeerDB(cast("Chain", None), cast("Path", None))
        node = a_handshake_node(peer_db=peer_db)
        peer = a_gossiping_peer(**{"automatic": True, kind: True})
        callback(node, message.serialize(), peer)
        assert bool(peer_db.addresses) is not ignored
        assert peer.addr_relay_enabled is not ignored
        assert peer.stats.addr_processed == (0 if ignored else 1)
        with pytest.raises(BTClibException):
            callback(node, b"\xff" * 9, peer)
        past = var_int.serialize(MAX_ADDR_TO_SEND + 1) + entry * (MAX_ADDR_TO_SEND + 1)
        with pytest.raises(BTClibException) as refused:
            callback(node, past, peer)
        assert isinstance(refused.value, MisbehavingError) is not ignored


@pytest.mark.parametrize("ibd", [True, False])
def test_a_transaction_from_a_block_relay_only_peer_drops_it(
    monkeypatch: pytest.MonkeyPatch, *, ibd: bool
) -> None:
    """ISS 1095: disconnected, not discouraged, in or out of IBD.

    Core's `TX` handler checks `RejectIncomingTxs` before anything else,
    its own IBD gate included. The transaction is not taken either.
    """
    monkeypatch.setattr(cb, "pre_verify_mempool_acceptance", lambda node, tx: 0)
    transaction = a_transaction()
    node = a_data_node(is_initial_block_download=ibd)
    peer = a_peer(id=3, automatic=True, block_relay=True)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged
    assert not node.mempool.contains_tx(transaction)


@pytest.mark.parametrize(
    ("wtxidrelay", "type_code"),
    [
        (True, InventoryType.MSG_WTX),
        (True, InventoryType.MSG_WITNESS_TX),
        (False, InventoryType.MSG_TX),
        (False, InventoryType.MSG_WITNESS_TX),
    ],
)
def test_a_transaction_announced_by_a_block_relay_only_peer_drops_it(
    *, wtxidrelay: bool, type_code: InventoryType
) -> None:
    """ISS 1095: the first transaction item ends the `inv` and the peer.

    The block announced ahead of it is taken and the one after it is
    not, and no `getheaders` goes out for either, as Core returns from
    its loop there. Before `BlockSynced`, where the transaction items
    are otherwise never read.
    """
    node = a_data_node(status=NodeStatus.HeaderSynced, block_index=an_inv_index())
    peer = a_peer(
        id=4, automatic=True, block_relay=True, wtxidrelay_received=wtxidrelay
    )
    items = [
        Inventory(InventoryType.MSG_BLOCK, b"\x11" * 32),
        Inventory(type_code, a_transaction().hash),
        Inventory(InventoryType.MSG_BLOCK, b"\x22" * 32),
    ]
    inv(node, Inv(items).serialize(), peer)
    assert peer.stopped == [True]
    assert not node.p2p_manager.discouraged
    assert peer.block_availability.last_unknown == b"\x11" * 32
    assert not peer.sent


@pytest.mark.parametrize(
    ("wtxidrelay", "type_code"),
    [(True, InventoryType.MSG_TX), (False, InventoryType.MSG_WTX)],
)
def test_the_kind_the_peer_does_not_relay_by_is_skipped_from_a_block_relay_only_peer(
    *, wtxidrelay: bool, type_code: InventoryType
) -> None:
    """ISS 1095: Core skips the item its `wtxidrelay` setting does not match.

    So it drops nobody, and the blocks after it are taken as usual.
    """
    node = a_data_node(status=NodeStatus.HeaderSynced, block_index=an_inv_index())
    peer = a_peer(
        id=4, automatic=True, block_relay=True, wtxidrelay_received=wtxidrelay
    )
    items = [
        Inventory(type_code, a_transaction().hash),
        Inventory(InventoryType.MSG_BLOCK, b"\x22" * 32),
    ]
    inv(node, Inv(items).serialize(), peer)
    assert not peer.stopped
    assert peer.block_availability.last_unknown == b"\x22" * 32


def test_a_transaction_announced_by_a_full_relay_peer_drops_nobody() -> None:
    """The control for the two tests above: the whole `inv` is taken."""
    node = a_data_node(status=NodeStatus.HeaderSynced, block_index=an_inv_index())
    peer = a_peer(id=4, automatic=True)
    items = [
        Inventory(InventoryType.MSG_BLOCK, b"\x11" * 32),
        Inventory(InventoryType.MSG_WTX, a_transaction().hash),
        Inventory(InventoryType.MSG_BLOCK, b"\x22" * 32),
    ]
    inv(node, Inv(items).serialize(), peer)
    assert not peer.stopped
    assert peer.block_availability.last_unknown == b"\x22" * 32


@pytest.mark.parametrize("feeler", [True, False])
def test_a_feeler_is_recorded_and_dropped_at_its_version_unasked_for_addresses(
    *, feeler: bool
) -> None:
    """ISS 1096: Core's `VERSION` handler ends a feeler once it has answered.

    The three answers and no `getaddr`, where a full-relay peer, the
    control, is sent one (ISS 1770: Core's `SetupAddressRelay` refuses a
    feeler). Then the address recorded as answered with the services the
    `version` names, same as the control, and only then the drop, after
    what was sent. ISS 1226: Core's `FinalizeNode` never calls
    `Connected` for a feeler, so the time of the address is the one
    gossip gave it.
    """
    heard = int(time.time()) - 3 * 24 * 3600
    dialled = peer_address("1.2.3.4", 18444, timestamp=heard)
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    # gossiped first: `add_active_address` records a known endpoint alone
    peer_db.add_addresses([dialled], time_penalty=0)
    peer = a_peer(inbound=False, automatic=True, feeler=feeler, address=dialled)
    version(a_handshake_node(peer_db=peer_db), a_version(), peer)
    assert not peer.stopped
    assert peer.relay_tx is not feeler
    assert peer.addr_relay_enabled is not feeler
    assert peer.getaddr_sent is not feeler
    assert peer.addr_token_bucket == (1.0 if feeler else 1.0 + MAX_ADDR_TO_SEND)
    (recorded,) = peer_db.active_addresses
    assert endpoint_key(recorded) == endpoint_key(dialled)
    assert recorded.services == ServiceFlags.NODE_NETWORK | ServiceFlags.NODE_WITNESS
    (known,) = peer_db.addresses
    assert known.timestamp == heard
    if feeler:
        assert commands(peer) == [
            "WtxidRelay",
            "SendAddrV2",
            "Verack",
            "stop_when_sent",
        ]
    else:
        assert commands(peer) == ["WtxidRelay", "SendAddrV2", "Verack", "GetAddr"]


def test_a_feeler_short_of_desirable_services_is_not_let_go_for_it() -> None:
    """`ExpectServicesFromConn` is false for `FEELER`, as for `MANUAL`."""
    node = a_handshake_node(
        status=NodeStatus.BlockSynced,
        peer_db=PeerDB(cast("Chain", None), cast("Path", None)),
    )
    peer = a_peer(inbound=False, automatic=True, feeler=True)
    version(node, a_version(services=ServiceFlags.NODE_WITNESS), peer)
    assert not peer.stopped
    assert commands(peer)[-1] == "stop_when_sent"


def test_a_feeler_without_the_witness_service_is_kept_through_its_version() -> None:
    """ISS 1138: `ExpectServicesFromConn` is false for `FEELER` too.

    A feeler is `conn.automatic`, so `_expects_services` has to exempt it
    by name, or the services check drops the feeler before Core's own
    `VERSION` handler ends it (btclib-org/btclib-node#1138, comment).
    """
    node = a_handshake_node(peer_db=PeerDB(cast("Chain", None), cast("Path", None)))
    peer = a_peer(inbound=False, automatic=True, feeler=True)
    version(node, a_version(services=ServiceFlags.NODE_NETWORK), peer)
    assert not peer.stopped
    assert commands(peer)[-1] == "stop_when_sent"


def test_a_new_header_with_more_work_than_the_tip_is_a_block_announcement(
    tmp_path: Path,
) -> None:
    """ISS 1100: Core's `m_last_block_announcement`, from `headers`.

    Stamped where the batch's last header is new and has more work than
    the active tip: not for a batch already known, nor for a fork of as
    much work as the tip.
    """
    genesis = RegTest().genesis.hash
    chain = generate_random_header_chain(2, genesis)
    with unstarted_node_context(tmp_path) as real:
        block_index = real.chainstate.block_index
        node = a_data_node(block_index=block_index)
        peer = a_peer()
        headers(node, Headers(chain).serialize(), peer)
        assert peer.last_block_announcement >= int(time.time()) - 1
        peer.last_block_announcement = 0
        headers(node, Headers(chain).serialize(), peer)
        assert peer.last_block_announcement == 0
        block_index.active_chain.extend(header.hash for header in chain)
        headers(
            node, Headers(generate_random_header_chain(2, genesis)).serialize(), peer
        )
        assert peer.last_block_announcement == 0
        headers(
            node, Headers(generate_random_header_chain(3, genesis)).serialize(), peer
        )
        assert peer.last_block_announcement > 0


@pytest.mark.parametrize("version", [0, -1])
def test_a_header_version_above_bip34_is_misbehaving_bad_version(
    an_index: BlockIndex, version: int
) -> None:
    """ISS 1262: a version of zero or below reaches Core's `bad-version`.

    btclib's own parse does not refuse this version on its own (closing
    btclib-org/btclib#2309): it is `add_headers`'s own height-gated
    check, not btclib's, that this depends on, and `headers` reads the
    batch unchecked so that check runs regardless
    (btclib-org/btclib-node#1511).
    """
    genesis = RegTest().genesis
    header = BlockHeader(
        version=version,
        previous_block_hash=genesis.hash,
        # fixed, and one nonce 0 does not solve at either version, so the
        # search below runs its step every time
        merkle_root=b"\x07" * 32,
        time=genesis.time + timedelta(seconds=1),
        bits=genesis.bits,
        nonce=0,
        check_validity=False,
    )
    while True:
        with suppress(BTClibValueError):
            header.assert_valid_pow(genesis.bits)
            break
        header.nonce += 1
    payload = Headers([header], check_validity=False).serialize(check_validity=False)
    with pytest.raises(MisbehavingError, match=r"bad-version\(0x"):
        headers(a_data_node(block_index=an_index), payload, a_peer())


def a_low_work_node(
    tmp_path: Path, minimum_blocks: int, buffer: int = 7017, **kwargs: Any
) -> Any:
    """Build a node over a real regtest index, holding genesis alone.

    Its `config.minimum_chain_work`, `-minimumchainwork`'s own, is
    `minimum_blocks` blocks of work, genesis included, while its chain's
    own stays regtest's zero, and it buffers `buffer` redownloaded
    headers: regtest's own commitment period stands, so a low-work sync's
    checks run as they do on regtest.
    """
    chainstate = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    node = a_data_node(block_index=chainstate.block_index, **kwargs)
    node.chainstate = chainstate
    node.config.minimum_chain_work = minimum_blocks * calculate_work(RegTest().genesis)
    node.chain = SimpleNamespace(
        consensus=RegTest().consensus,
        pow_limit_bits=RegTest().pow_limit_bits,
        headers_sync_params=HeadersSyncParams(275, buffer),
    )
    return node


def sent_getheaders(peer: Any) -> list[GetHeaders]:
    """Return the `getheaders` sent to `peer`, in order."""
    return [message for message in peer.sent if isinstance(message, GetHeaders)]


def test_the_anti_dos_threshold_is_read_at_the_active_tip() -> None:
    """The tip's chain work and its own bits, and `-minimumchainwork`.

    The tip is the active chain's last block, genesis being its first,
    and the 144 blocks btclib takes off are the tip's own work.
    """
    work = calculate_work(RegTest().genesis)
    tip = SimpleNamespace(header=SimpleNamespace(bits=RegTest().genesis.bits))
    block_index = SimpleNamespace(
        active_chain=[b"genesis", b"tip"],
        chainwork={b"genesis": work, b"tip": 10**6},
        get_block_info={b"tip": tip}.__getitem__,
    )
    node: Any = SimpleNamespace(
        chainstate=SimpleNamespace(block_index=block_index),
        config=SimpleNamespace(minimum_chain_work=0),
    )
    assert cb._anti_dos_work_threshold(node) == 10**6 - 144 * work
    node.config.minimum_chain_work = 10**7
    assert cb._anti_dos_work_threshold(node) == 10**7


def test_a_chain_start_is_read_off_the_index(tmp_path: Path) -> None:
    """The header, its height, work and median time past, and its locator."""
    chainstate = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    block_index = chainstate.block_index
    chain = generate_random_header_chain(12, RegTest().genesis.hash)
    block_index.add_headers(chain)
    start = cb._chain_start(block_index, chain[-1].hash)
    assert start.header == chain[-1]
    assert start.height == 12
    assert start.chain_work == 13 * calculate_work(RegTest().genesis)
    # the eleven latest, a second apart: the median is the sixth from the top
    assert start.median_time_past == int(chain[6].time.timestamp())
    assert start.locator == tuple(block_index.locator_entries(chain[-1].hash))
    chainstate.close()


def test_low_work_headers_are_stored_nowhere_even_after_a_reopen(
    tmp_path: Path,
) -> None:
    """ISS 1246's own probe: a header each, off genesis, below the minimum.

    Each batch is short, so no sync starts for it, and none is indexed, in
    memory or on disk; nor is its peer punished for it.
    """
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    block_index = node.chainstate.block_index
    spam = [
        generate_random_header_chain(1, RegTest().genesis.hash)[0] for _ in range(5)
    ]
    peer = a_peer()
    for header in spam:
        headers(node, Headers([header]).serialize(), peer)
    assert all(h.hash not in block_index.header_dict for h in spam)
    assert peer.headers_sync is None
    assert not peer.sent
    node.chainstate.close()
    reopened = Chainstate(tmp_path, RegTest(), Logger(debug=True))
    assert all(h.hash not in reopened.block_index.header_dict for h in spam)
    reopened.close()


def test_a_short_low_work_batch_answers_the_getheaders_and_nothing_else(
    tmp_path: Path,
) -> None:
    """It connects, so the request in flight is answered, then it is ignored."""
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    peer = a_peer()
    node.download_manager.last_getheaders_timestamps[peer.id] = time.time()
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    headers(node, Headers(chain).serialize(), peer)
    assert peer.id not in node.download_manager.last_getheaders_timestamps
    assert not peer.sent
    assert peer.block_availability == BlockAvailability()
    node.chainstate.close()


@pytest.mark.parametrize(("surplus", "indexed"), [(0, True), (1, False)])
def test_a_batch_reaching_the_threshold_exactly_is_indexed(
    tmp_path: Path,
    surplus: int,
    indexed: bool,  # noqa: FBT001
) -> None:
    """Core's `total_work < minimum_chain_work`: the threshold itself is enough.

    Genesis and three headers against a minimum of four blocks, then five.
    """
    node = a_low_work_node(tmp_path, minimum_blocks=4 + surplus)
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    headers(node, Headers(chain).serialize(), a_peer())
    assert (chain[-1].hash in node.chainstate.block_index.header_dict) is indexed
    node.chainstate.close()


def test_a_known_batch_is_processed_whatever_its_work(tmp_path: Path) -> None:
    """Core's `IsAncestorOfBestHeaderOrTip`: already held, so it costs nothing.

    Indexed before the minimum was raised; re-sent, it is processed, and
    the peer is known to have its last block.
    """
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    node.chainstate.block_index.add_headers(chain)
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    assert peer.block_availability.best_known == chain[-1].hash
    node.chainstate.close()


def test_a_full_low_work_batch_starts_a_sync_and_asks_on_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's `TryLowWorkHeadersSync`: a sync from where the batch connects.

    Nothing is indexed, and the next `getheaders` asks from the batch's
    last header, then from genesis, the chain start's own locator.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    peer = a_peer()
    headers(node, Headers(chain).serialize(), peer)
    assert isinstance(peer.headers_sync, HeadersSyncState)
    assert peer.headers_sync.state is State.PRESYNC
    assert peer.headers_sync._minimum_required_work == (
        50 * calculate_work(RegTest().genesis)
    )
    assert chain[0].hash not in node.chainstate.block_index.header_dict
    (request,) = sent_getheaders(peer)
    assert request.locator == (chain[-1].hash, RegTest().genesis.hash)
    assert peer.id in node.download_manager.last_getheaders_timestamps
    node.chainstate.close()


def test_a_clock_far_behind_the_chain_start_starts_no_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clock over two hours behind the chain start starts no sync.

    btclib refuses to build it. The chain start is genesis, whose median
    time past is its own time. The batch is not indexed, and the error is
    no `MisbehavingError`, so `handle_p2p` keeps the peer.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    genesis_time = RegTest().genesis.time
    late = genesis_time - timedelta(hours=2, seconds=1)
    monkeypatch.setattr(clock, "now_utc", lambda: late)
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    peer = a_peer()
    with pytest.raises(BTClibValueError, match="the clock is more than 120 minutes"):
        headers(node, Headers(chain).serialize(), peer)
    assert peer.headers_sync is None
    assert chain[0].hash not in node.chainstate.block_index.header_dict
    assert not sent_getheaders(peer)
    node.chainstate.close()


def test_a_sync_taking_a_short_batch_below_the_work_ends_quietly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short batch continuing the sync is a chain that ended too light.

    The sync ends, nothing more is asked, and the peer is kept.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    node = a_low_work_node(
        tmp_path, minimum_blocks=50, status=NodeStatus.SyncingHeaders
    )
    chain = generate_random_header_chain(5, RegTest().genesis.hash)
    peer = a_peer()
    headers(node, Headers(chain[:3]).serialize(), peer)
    headers(node, Headers(chain[3:]).serialize(), peer)
    assert peer.headers_sync is None
    assert len(sent_getheaders(peer)) == 1
    # nothing of it was indexed, so it is no end of header sync either
    assert node.status == NodeStatus.SyncingHeaders
    node.chainstate.close()


def test_an_empty_batch_ends_a_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core resets `m_headers_sync` on an empty `headers`: nothing to give."""
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    peer = a_peer()
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    headers(node, Headers(chain).serialize(), peer)
    assert peer.headers_sync is not None
    headers(node, Headers([]).serialize(), peer)
    assert peer.headers_sync is None
    node.chainstate.close()


def test_a_sync_refusing_a_batch_is_dropped_and_its_peer_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch not continuing the sync ends it, and is weighed on its own.

    Core's `IsContinuationOfLowWorkHeadersSync` hands a refused batch back
    unchanged: this one is short and light, so it is ignored, and nothing
    punishes the peer for the sync's end.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    peer = a_peer()
    headers(
        node,
        Headers(generate_random_header_chain(3, RegTest().genesis.hash)).serialize(),
        peer,
    )
    other = generate_random_header_chain(2, RegTest().genesis.hash)
    headers(node, Headers(other).serialize(), peer)
    assert peer.headers_sync is None
    assert other[0].hash not in node.chainstate.block_index.header_dict
    assert len(sent_getheaders(peer)) == 1
    node.chainstate.close()


def a_synced_chain(node: Any, peer: Any, chain: list[BlockHeader], batch: int) -> None:
    """Send `chain` twice in batches of `batch`, as the sync asks for it."""
    for _ in range(2):
        for start in range(0, len(chain), batch):
            headers(node, Headers(chain[start : start + batch]).serialize(), peer)


def test_a_sync_clearing_the_work_indexes_the_whole_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PRESYNC to the work, REDOWNLOAD from genesis, then all of it indexed.

    Released headers are processed as any others: the peer has the last
    one, and it is fetched towards.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    node = a_low_work_node(tmp_path, minimum_blocks=10)
    chain = generate_random_header_chain(9, RegTest().genesis.hash)
    peer = a_peer()
    a_synced_chain(node, peer, chain, 3)
    block_index = node.chainstate.block_index
    assert all(h.hash in block_index.header_dict for h in chain)
    assert peer.headers_sync is None
    assert peer.block_availability.best_known == chain[-1].hash
    assert node.download_manager.direct_fetches[-1] == (peer.id, chain[-1].hash)
    # PRESYNC's two requests and REDOWNLOAD's first two, then the last
    # full batch indexed asks on from its own tip, as any full batch does
    assert [r.locator[0] for r in sent_getheaders(peer)] == [
        chain[2].hash,
        chain[5].hash,
        RegTest().genesis.hash,
        chain[2].hash,
        chain[5].hash,
        chain[8].hash,
    ]
    node.chainstate.close()


def test_a_short_message_releasing_a_full_batch_is_weighed_for_dropping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core asks whether to drop the peer by the message's `nCount`.

    The short last message of a REDOWNLOAD reaches the target and
    releases every header held: more than a full batch, from a message
    short of one. The peer is still asked about, and kept, the released
    chain having the work.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    asked: list[int] = []

    def recording(node: Any, conn: Any) -> bool:
        asked.append(conn.id)
        return disconnect_if_insufficient_work(node, conn)

    monkeypatch.setattr(cb, "disconnect_if_insufficient_work", recording)
    node = a_low_work_node(tmp_path, minimum_blocks=9, is_initial_block_download=True)
    chain = generate_random_header_chain(8, RegTest().genesis.hash)
    peer = a_peer(automatic=True)
    for _ in range(2):  # PRESYNC, then REDOWNLOAD
        for start in (0, 3, 6):
            headers(node, Headers(chain[start : start + 3]).serialize(), peer)
    assert asked == [peer.id]
    assert all(h.hash in node.chainstate.block_index.header_dict for h in chain)
    assert peer.headers_sync is None
    assert not peer.stopped
    node.chainstate.close()


def test_headers_released_while_the_sync_goes_on_ask_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core asks for more only `!have_headers_sync`: the sync asks already.

    A buffer of one releases headers before the target: the message
    carried a full batch, so it neither ends header sync nor asks twice,
    and a peer this node dialled is not weighed for dropping, whatever
    the few headers released weigh.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    node = a_low_work_node(
        tmp_path,
        minimum_blocks=10,
        buffer=1,
        status=NodeStatus.SyncingHeaders,
        is_initial_block_download=True,
    )
    chain = generate_random_header_chain(9, RegTest().genesis.hash)
    peer = a_peer(automatic=True)
    for start in (0, 3, 6):
        headers(node, Headers(chain[start : start + 3]).serialize(), peer)
    peer.sent.clear()
    headers(node, Headers(chain[:3]).serialize(), peer)
    assert chain[1].hash in node.chainstate.block_index.header_dict
    assert chain[2].hash not in node.chainstate.block_index.header_dict
    (request,) = sent_getheaders(peer)
    assert request.locator[0] == chain[2].hash
    assert node.status == NodeStatus.SyncingHeaders
    assert peer.headers_sync is not None
    assert not peer.stopped
    node.chainstate.close()


def test_a_released_header_failing_its_checks_is_punished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work was checked twice; the header itself is not, until released.

    A header dated before the median of those before it passes both
    phases, which weigh work alone, and is refused when indexed.
    """
    monkeypatch.setattr(cb, "MAX_HEADERS_RESULTS", 3)
    node = a_low_work_node(tmp_path, minimum_blocks=7)
    chain = generate_random_header_chain(4, RegTest().genesis.hash)
    stale = BlockHeader(
        version=4,
        previous_block_hash=chain[-1].hash,
        merkle_root=secrets.token_bytes(32),
        time=RegTest().genesis.time,
        bits=RegTest().pow_limit_bits,
        nonce=0,
        check_validity=False,
    )
    brute_force_nonce(stale)
    chain += [stale, *generate_random_header_chain(1, stale.hash, chain[3].time)]
    peer = a_peer()
    for start in (0, 3, 0):
        headers(node, Headers(chain[start : start + 3]).serialize(), peer)
    with pytest.raises(MisbehavingError, match=r"^time-too-old$"):
        headers(node, Headers(chain[3:]).serialize(), peer)
    assert chain[3].hash in node.chainstate.block_index.header_dict
    assert stale.hash not in node.chainstate.block_index.header_dict
    node.chainstate.close()


@pytest.mark.parametrize(("height", "indexed"), [(6, True), (5, False)])
def test_a_block_s_new_header_below_the_threshold_is_not_indexed(
    tmp_path: Path,
    height: int,
    indexed: bool,  # noqa: FBT001
) -> None:
    """ISS 1505: Core's `min_pow_checked` in the `BLOCK` arm, bound included.

    The tip is at 150, so the threshold is the tip's work less 144 blocks:
    seven blocks of work, genesis in. A block at 6 off the active chain
    brings exactly that, one at 5 a block less: its header is refused as
    `too-little-chainwork` and its peer is not punished for it.
    """
    node = an_unrequested_block_node(tmp_path, 150)
    block = a_block_at(node, height, fork=height - 1)
    deliver(node, block)
    block_index = node.chainstate.block_index
    assert (block.header.hash in block_index.header_dict) is indexed
    assert node.added == []
    node.chainstate.close()


def test_a_requested_block_on_a_low_work_chain_is_refused_all_the_same(
    tmp_path: Path,
) -> None:
    """ISS 1505: Core weighs the work whether the block was asked for or not."""
    node = an_unrequested_block_node(tmp_path, 150)
    block = a_block_at(node, 5, fork=4)
    asked = a_peer(download_queue=[block.header.hash])
    deliver(node, block, asked)
    assert block.header.hash not in node.chainstate.block_index.header_dict
    assert node.added == []
    node.chainstate.close()


@pytest.mark.usefixtures("activations")
@pytest.mark.parametrize(("surplus", "indexed"), [(0, True), (1, False)])
def test_a_block_s_new_header_is_weighed_against_minimumchainwork(
    tmp_path: Path,
    surplus: int,
    indexed: bool,  # noqa: FBT001
) -> None:
    """ISS 1505: the threshold's floor is `-minimumchainwork`, not the chain's.

    Core's `GetAntiDoSWorkThreshold` reads `MinimumChainWork()`: here
    `config.minimum_chain_work` is the new block's own chain work, or one
    more, while regtest's own stays zero.
    """
    node = an_unrequested_block_node(tmp_path, 1)
    block = a_block_at(node, 2)
    block_index = node.chainstate.block_index
    work = block_index.chainwork[block_index.active_chain[-1]] + calculate_work(
        block.header
    )
    node.config.minimum_chain_work = work + surplus
    deliver(node, block)
    assert (block.header.hash in block_index.header_dict) is indexed
    node.chainstate.close()


def test_a_peer_holding_addr_is_never_rate_limited() -> None:
    """ISS 1320: Core's `NetPermissionFlags::Addr` skips the token bucket.

    The three addresses are all processed, and the bucket is spent down to
    nothing and no further, as Core's `else` branch has it.
    """
    given = [a_gossiped_address(f"1.2.3.{n}") for n in (1, 2, 3)]
    peer_db = PeerDB(cast("Chain", None), cast("Path", None))
    node = a_handshake_node(peer_db=peer_db)
    peer = a_peer(permissions=NetPermissionFlags.ADDR)
    addrv2(node, AddrV2(given).serialize(), peer)
    assert peer_db.addresses == {_as_stored(a) for a in given}
    assert peer.stats.addr_processed == len(given)
    assert peer.stats.addr_rate_limited == 0
    assert 0 <= peer.addr_token_bucket < 1


def test_a_peer_holding_addr_is_answered_from_a_draw_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1320: `GetAddressesUnsafe` for `Addr`, no cache read or written.

    The first peer fills the cache; an address learnt afterwards is in
    what the peer holding `ADDR` is sent and not in what a third is.
    """
    monkeypatch.setattr(PeerDB, "get_addr", an_unsampled_table)
    now = int(time.time())
    first = peer_address("1.2.3.4", 18444, timestamp=now)
    later = peer_address("1.2.3.5", 18444, timestamp=now)
    node, plain, sent = make_node([first], prefer_addressv2=True)
    getaddr(node, b"", plain)
    node.p2p_manager.peer_db.addresses.add(later)
    privileged, third = another_conn(sent), another_conn(sent)
    privileged.permissions = NetPermissionFlags.ADDR
    privileged.prefer_addressv2 = third.prefer_addressv2 = True
    getaddr(node, b"", privileged)
    getaddr(node, b"", third)
    assert [set(answer.addresses) for answer in sent] == [
        {first},
        {first, later},
        {first},
    ]


def test_a_peer_holding_no_ban_has_its_headers_taken_below_the_minimum_work(
    tmp_path: Path,
) -> None:
    """ISS 1320: Core sets `already_validated_work` for a `NoBan` peer.

    The batch `test_a_short_low_work_batch_answers_the_getheaders_and_
    nothing_else` ignores is indexed.
    """
    node = a_low_work_node(tmp_path, minimum_blocks=50)
    chain = generate_random_header_chain(3, RegTest().genesis.hash)
    headers(
        node,
        Headers(chain).serialize(),
        a_peer(permissions=NetPermissionFlags.NO_BAN),
    )
    assert chain[-1].hash in node.chainstate.block_index.header_dict
    node.chainstate.close()


def test_a_peer_holding_download_is_answered_below_the_minimum_work(
    an_index: BlockIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISS 1320: Core's `getheaders` gate passes `Download`, and so `NoBan`."""
    active = activated(an_index, generate_random_header_chain(2, _GENESIS))
    node = a_data_node(block_index=an_index)
    work = an_index.chainwork[an_index.active_chain[-1]] + 1
    monkeypatch.setattr(node.config, "minimum_chain_work", work)
    message = GetHeaders(PROTOCOL_VERSION, [_GENESIS], _NO_STOP).serialize()
    for permission in (NetPermissionFlags.DOWNLOAD, NetPermissionFlags.NO_BAN):
        peer = a_peer(permissions=permission)
        getheaders(node, message, peer)
        (sent,) = peer.sent
        assert [header.hash for header in sent.headers] == active
    other = a_peer(permissions=NetPermissionFlags.RELAY)
    getheaders(node, message, other)
    (sent,) = other.sent
    assert not list(sent.headers)


def test_a_pruned_node_serves_a_no_ban_peer_below_its_retained_depth() -> None:
    """ISS 1320: Core's prune-height guard is `!HasPermission(NoBan)`."""
    block_index = a_tall_block_index(MIN_BLOCKS_TO_KEEP + 10)
    block = a_block()
    node = a_data_node(block_index=block_index, block_db=a_block_store(block))
    node.config.pruned = True
    peer = a_peer(permissions=NetPermissionFlags.NO_BAN)
    items = [Inventory(InventoryType.MSG_BLOCK, held_at(block_index, 0, block))]
    getdata(node, GetData(items).serialize(), peer)
    (answer,) = peer.sent
    assert isinstance(answer, RawBlock)
    assert not peer.stopped


def test_a_transaction_the_mempool_holds_is_announced_for_a_force_relay_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISS 1320: Core relays a known transaction from a `ForceRelay` peer.

    Reported to the download manager as received from that peer; from a
    peer without the permission it is dropped, as before.
    """
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, 999, []),
    )
    transaction = a_transaction()
    node = a_data_node()
    message = TxMsg(transaction, include_witness=True).serialize()
    relay(node, message, a_peer(id=3))
    node.download_manager.received_txs.clear()
    tx(node, message, a_peer(id=4))
    assert node.download_manager.received_txs == []
    tx(node, message, a_peer(id=6, permissions=NetPermissionFlags.RELAY))
    assert node.download_manager.received_txs == []
    tx(node, message, a_peer(id=5, permissions=NetPermissionFlags.FORCE_RELAY))
    assert node.download_manager.received_txs == [(5, transaction.hash)]


@pytest.mark.parametrize("ibd", [True, False])
@pytest.mark.parametrize("by_wtxid", [True, False])
def test_a_transaction_inv_is_recorded_in_the_peer_s_own_relay_mode(
    by_wtxid: bool,  # noqa: FBT001
    ibd: bool,  # noqa: FBT001
) -> None:
    """ISS 1630: Core's `AddKnownTx` runs on the matching items, in IBD too."""
    transaction = a_transaction()
    node = a_data_node(is_initial_block_download=ibd)
    peer = a_peer(id=4, wtxidrelay_received=by_wtxid)
    items = [
        Inventory(InventoryType.MSG_WTX, transaction.hash),
        Inventory(InventoryType.MSG_TX, transaction.id),
    ]
    inv(node, Inv(items).serialize(), peer)
    kept, skipped = (
        (transaction.hash, transaction.id)
        if by_wtxid
        else (transaction.id, transaction.hash)
    )
    assert kept in peer.known_tx_inventory
    assert skipped not in peer.known_tx_inventory


@pytest.mark.parametrize("by_wtxid", [True, False])
def test_a_transaction_a_peer_sent_is_recorded_as_known_to_it(
    monkeypatch: pytest.MonkeyPatch,
    by_wtxid: bool,  # noqa: FBT001
) -> None:
    """ISS 1630: Core's `AddKnownTx` on a received `tx`, by the peer's hash."""
    monkeypatch.setattr(
        cb,
        "pre_verify_mempool_acceptance",
        lambda node, tx: MempoolCandidate(0, 999, []),
    )
    transaction = a_transaction()
    node = a_data_node()
    peer = a_peer(id=4, wtxidrelay_received=by_wtxid)
    tx(node, TxMsg(transaction, include_witness=True).serialize(), peer)
    kept, skipped = (
        (transaction.hash, transaction.id)
        if by_wtxid
        else (transaction.id, transaction.hash)
    )
    assert kept in peer.known_tx_inventory
    assert skipped not in peer.known_tx_inventory
