#!/usr/bin/env python3
"""Change the required DVN stack of one lane in two Safe steps, with plain eth_calls.

A packet is verified by the DVNs its source's *send* config names, while the destination's
*receive* config decides which DVNs must have verified it. Making a new DVN required on both ends at
once would strand every packet already in flight, and every packet sent from the end that has not
executed yet. So the change goes out in two steps, each on both ends of the lane:

  --step send     setConfig(oapp, SendUln302, ...)     every packet sent from now on pays the new stack
  --step receive  setConfig(oapp, ReceiveUln302, ...)  the new stack becomes required

Execute the receive step only after the send step has executed on both chains, a packet sent after it
in each direction shows the new DVN verifying (`--packet`), and every packet sent before it has been
committed on its destination (`--status`). To back out, run the steps the other way round: receive
first, then send. One change either adds DVNs or removes them: to replace a DVN, add the new one (send,
then receive), then remove the old one (receive, then send).

The desired stack and confirmations come from config/dvn and config/confirmations exactly as
SetDVNs.s.sol builds them (craftDvnStack, getConfirmations): one address per DVN set on both ends,
sorted ascending, and the optional DVN count pinned to NIL. The OFTs come from scripts/L0Constants.sol,
the chains from scripts/L0Config.json, through the helpers of DeprecateChain/generate-unforkable-batches.py.

Each route is checked against live state, and if either end has a route to review nothing is written:
  peer 0                            -> skipped, the route is retired (a sealed FPI lane, for example)
  peer is not the expected peer     -> NEEDS REVIEW
  the library the OFT uses for the eid is not the one this step configures -> NEEDS REVIEW
  the other end's OFT does not use the 302 library whose config the ordering checks read -> NEEDS REVIEW
  the endpoint delegate is not the Safe that executes the batch -> NEEDS REVIEW
  config/confirmations has the receive end asking for more confirmations than the send end sends with
                                    -> NEEDS REVIEW
  the app ULN config is already the desired one -> nothing is emitted for it
A step also warns when executing it now would leave packets waiting for a DVN, or for confirmations,
that their source does not provide: the receive step while the other end does not yet send what it will
require, or, when it makes the receive config stricter, while the other end has packets for it that are
not committed yet; the send step while the other end still requires what it stops sending (backing out).
A dry run also says whether its calls match the batch already written.

`--hop-num-dvns N` (receive step) also sets RemoteHopV2.numDVNs on the spoke end. quoteHop() multiplies
the local DVN quote by it, and every spoke carries the DVN count of its lane to Fraxtal there.

Every emitted call is eth_call'd from the Safe that executes it, then the whole batch is simulated the
way the Safe runs it: a delegatecall from the Safe into MultiSendCallOnly (`cast call --delegate`).
Chains forge cannot fork (Somnia) are covered the same way.

Usage (dry run unless --write):
  ./generate-lane-dvn-batches.py --lane 252,5031 --step send --out-dir somnia-canary --write
  ./generate-lane-dvn-batches.py --lane 252,5031 --step receive --hop-num-dvns 5 --out-dir somnia-canary --write
  # Between the steps: per direction, the send and receive configs in force and the packets not yet committed.
  ./generate-lane-dvn-batches.py --lane 252,5031 --status
  # What the source paid for the packet a transaction sent, and which DVNs have verified it.
  ./generate-lane-dvn-batches.py --lane 252,5031 --packet 252:0x<txHash>

Env: RPC_URL_<chainid> overrides a chain's L0Config RPC.
"""

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys

sys.dont_write_bytecode = True  # importing the sibling script must not leave a __pycache__ in the repo
HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "generate_unforkable_batches", os.path.join(HERE, "..", "..", "DeprecateChain", "generate-unforkable-batches.py")
)
gub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gub)

ROOT = gub.ROOT
DVN_DIR = os.path.join(ROOT, "config/dvn")
CONFIRMATIONS_DIR = os.path.join(ROOT, "config/confirmations")
GENERATED_DIR = os.path.join(HERE, "generated")

FRAXTAL_CHAIN_ID = 252
FRAXTAL_EID = 30255
# SetDVNs.DvnStack field order; craftDvnStack visits them in this order before sorting.
DVN_KEYS = ["bcwGroup", "canary", "frax", "horizen", "lz", "nethermind", "stargate"]
NIL_DVN_COUNT = 255
CONFIG_TYPE_ULN = 2
ULN_TUPLE = "(uint64,uint8,uint8,uint8,address[],address[])"
SET_CONFIG_SIG = "setConfig(address,address,(uint32,uint32,bytes)[])"

# Same address on every spoke (CREATE2).
REMOTE_HOP_V2 = "0x0000006D38568b00B457580b734e0076C62de659"
FRAXTAL_HOP_V2 = "0x00000000e18aFc20Afe54d4B2C8688bB60c06B36"
# MultiSendCallOnly v1.3.0, canonical deployment. The Safe tooling batches Fraxtal transactions through
# the eip155 deployment 0xA1dabEF33b3B82c7814B6D82A79e50F4AC44102B, which runs the same code; Somnia only
# has this one. The address changes the safeTxHash, not what the batch does.
MULTISEND_CALL_ONLY = "0x40A2aCCbd92BCA938b02010E17A5b8929b49130D"
DEFAULT_ADMIN_ROLE = "0x" + "00" * 32

SEL_DELEGATES = "0x587cde1e"          # delegates(address)
SEL_OUTBOUND_NONCE = "0x9c6d7340"     # outboundNonce(address,uint32,bytes32)
SEL_INBOUND_NONCE = "0xa0dd43fc"      # inboundNonce(address,uint32,bytes32)
SEL_NUM_DVNS = "0xb218b198"           # numDVNs()
SEL_HAS_ROLE = "0x91d14854"           # hasRole(bytes32,address)
SEL_REMOTE_HOP = "0x21ad0b45"         # remoteHop(uint32)
SEL_HASH_LOOKUP = "0x3c782a52"        # hashLookup(bytes32,bytes32,address)
SEL_INBOUND_PAYLOAD_HASH = "0xc9fc7bcd"  # inboundPayloadHash(address,uint32,bytes32,uint64)
SEL_LAZY_INBOUND_NONCE = "0x5b17bb70"    # lazyInboundNonce(address,uint32,bytes32)
SEL_GET_ULN_CONFIG = "0x43ea4fa9"        # getUlnConfig(address,uint32)
TOPIC_PACKET_SENT = "0x1ab700d4ced0c005b164c0f789fd09fcbb0156d4c2041b8a3bfbcd961cd1567f"  # PacketSent(bytes,bytes,address)
TOPIC_DVN_FEE_PAID = "0x07ea52d82345d6e838192107d8fd7123d9c2ec8e916cd0aad13fd2b60db24644"  # DVNFeePaid(address[],address[],uint256[])

STEPS = {
    "send": {"prefix": "1-SetSendConfig", "lib_key": "sendLib302", "confirmations_key": "sendConfirmations"},
    "receive": {"prefix": "2-SetReceiveConfig", "lib_key": "receiveLib302", "confirmations_key": "receiveConfirmations"},
}


class NeedsReview(Exception):
    pass


def selectors_match():
    """The hardcoded selectors above, recomputed, so a typo cannot reach a batch."""
    expected = {
        SEL_DELEGATES: "delegates(address)",
        SEL_OUTBOUND_NONCE: "outboundNonce(address,uint32,bytes32)",
        SEL_INBOUND_NONCE: "inboundNonce(address,uint32,bytes32)",
        SEL_NUM_DVNS: "numDVNs()",
        SEL_HAS_ROLE: "hasRole(bytes32,address)",
        SEL_REMOTE_HOP: "remoteHop(uint32)",
        SEL_HASH_LOOKUP: "hashLookup(bytes32,bytes32,address)",
        SEL_INBOUND_PAYLOAD_HASH: "inboundPayloadHash(address,uint32,bytes32,uint64)",
        SEL_LAZY_INBOUND_NONCE: "lazyInboundNonce(address,uint32,bytes32)",
        SEL_GET_ULN_CONFIG: "getUlnConfig(address,uint32)",
        gub.SEL_PEERS: "peers(uint32)",
        gub.SEL_GET_SEND_LIBRARY: "getSendLibrary(address,uint32)",
        gub.SEL_GET_RECEIVE_LIBRARY: "getReceiveLibrary(address,uint32)",
        gub.SEL_GET_APP_ULN_CONFIG: "getAppUlnConfig(address,uint32)",
    }
    for selector, signature in expected.items():
        if gub.cast("sig", signature) != selector:
            raise RuntimeError(f"selector {selector} is not {signature}")
    for topic, signature in ((TOPIC_PACKET_SENT, "PacketSent(bytes,bytes,address)"),
                             (TOPIC_DVN_FEE_PAID, "DVNFeePaid(address[],address[],uint256[])")):
        if gub.cast("keccak", signature) != topic:
            raise RuntimeError(f"topic {topic} is not {signature}")


# ---------------------------------------------------------------- desired config (mirrors SetDVNs.s.sol)

def dvn_stack(src_chain_id, dst_chain_id):
    """craftDvnStack(src, dst): the src-chain address of every DVN set on both ends, ascending."""
    src = json.load(open(os.path.join(DVN_DIR, f"{src_chain_id}.json")))[str(dst_chain_id)]
    dst = json.load(open(os.path.join(DVN_DIR, f"{dst_chain_id}.json")))[str(src_chain_id)]
    stack = []
    for key in DVN_KEYS:
        src_set, dst_set = int(src[key], 16) != 0, int(dst[key], 16) != 0
        if src_set != dst_set:
            raise RuntimeError(f"DVN Stack misconfigured: {src_chain_id} <> {dst_chain_id} - {key}")
        if src_set:
            stack.append(gub.checksum(src[key]))
    return sorted(stack, key=lambda a: int(a, 16))


def confirmations(src_chain_id, dst_chain_id, key):
    entry = json.load(open(os.path.join(CONFIRMATIONS_DIR, f"{src_chain_id}.json")))[str(dst_chain_id)]
    return int(entry[key])


def desired_uln(src_chain_id, dst_chain_id, step):
    stack = dvn_stack(src_chain_id, dst_chain_id)
    return {
        "confirmations": confirmations(src_chain_id, dst_chain_id, STEPS[step]["confirmations_key"]),
        "requiredDVNCount": len(stack),
        "optionalDVNCount": NIL_DVN_COUNT,
        "optionalDVNThreshold": 0,
        "requiredDVNs": stack,
        "optionalDVNs": [],
    }


def check_confirmations(sender_id, receiver_id):
    """DVNs verify with the sender's send confirmations, and the receiver needs at least its own number.
    A receive config asking for more than the sender sends with would never verify a packet."""
    send = confirmations(sender_id, receiver_id, "sendConfirmations")
    receive = confirmations(receiver_id, sender_id, "receiveConfirmations")
    if receive > send:
        raise NeedsReview(f"{receiver_id} needs {receive} confirmations from {sender_id}, which sends with {send}")


def dvn_pairs(src_chain_id, dst_chain_id):
    """{DVN key: (its address on src, its address on dst)} for every DVN config/dvn sets on both ends."""
    dvn_stack(src_chain_id, dst_chain_id)  # same both-ends check as SetDVNs.s.sol
    src = json.load(open(os.path.join(DVN_DIR, f"{src_chain_id}.json")))[str(dst_chain_id)]
    dst = json.load(open(os.path.join(DVN_DIR, f"{dst_chain_id}.json")))[str(src_chain_id)]
    return {key: (gub.checksum(src[key]), gub.checksum(dst[key])) for key in DVN_KEYS if int(src[key], 16) != 0}


def unmet(receive_uln, send_uln, pairs):
    """What receive_uln needs that a packet sent under send_uln does not get: such a packet could never
    commit. pairs = dvn_pairs(sender, receiver); a DVN config/dvn does not know shows as its address."""
    by_sender = {s.lower(): key for key, (s, _) in pairs.items()}
    by_receiver = {r.lower(): key for key, (_, r) in pairs.items()}
    paid = {by_sender.get(a.lower(), a) for a in send_uln["requiredDVNs"] + send_uln["optionalDVNs"]}
    needed = [by_receiver.get(a.lower(), a) for a in receive_uln["requiredDVNs"]]
    problems = [key for key in needed if key not in paid]
    optional = [by_receiver.get(a.lower(), a) for a in receive_uln["optionalDVNs"]]
    if receive_uln["optionalDVNThreshold"] > sum(key in paid for key in optional):
        problems.append(f"{receive_uln['optionalDVNThreshold']} of the optional {', '.join(optional)}")
    if send_uln["confirmations"] < receive_uln["confirmations"]:
        problems.append(f"{receive_uln['confirmations']} confirmations (sent with {send_uln['confirmations']})")
    return problems


def tightens(new, old):
    """Whether receive config `new` can refuse a packet that receive config `old`, on the same chain, accepts."""
    old_required = {a.lower() for a in old["requiredDVNs"]}
    if any(a.lower() not in old_required for a in new["requiredDVNs"]) or new["confirmations"] > old["confirmations"]:
        return True
    if new["optionalDVNThreshold"] == 0:
        return False
    same_optional = {a.lower() for a in new["optionalDVNs"]} == {a.lower() for a in old["optionalDVNs"]}
    return not (same_optional and new["optionalDVNThreshold"] <= old["optionalDVNThreshold"])


# ---------------------------------------------------------------- ABI helpers

def abi_array(buf, index):
    """The words of the dynamic array whose offset is word `index` of buf."""
    offset = gub.read_word(buf, index)
    length = int.from_bytes(buf[offset:offset + 32], "big")
    return [int.from_bytes(buf[offset + 32 * (i + 1): offset + 32 * (i + 2)], "big") for i in range(length)]


def abi_address_array(buf, index):
    return [gub.checksum(f"0x{value & ((1 << 160) - 1):040x}") for value in abi_array(buf, index)]


def decode_uln(raw):
    """A UlnConfig returned on its own (abi.encode(struct)): offset word, then the tuple."""
    head = raw[gub.read_word(raw, 0):]
    return {
        "confirmations": gub.read_word(head, 0),
        "requiredDVNCount": gub.read_word(head, 1),
        "optionalDVNCount": gub.read_word(head, 2),
        "optionalDVNThreshold": gub.read_word(head, 3),
        "requiredDVNs": abi_address_array(head, 4),
        "optionalDVNs": abi_address_array(head, 5),
    }


def uln_literal(uln):
    return (f"({uln['confirmations']},{uln['requiredDVNCount']},{uln['optionalDVNCount']},"
            f"{uln['optionalDVNThreshold']},[{','.join(uln['requiredDVNs'])}],[{','.join(uln['optionalDVNs'])}])")


def encode_uln(uln):
    return "0x" + gub.calldata(f"x({ULN_TUPLE})", uln_literal(uln))[10:]


def same_uln(a, b):
    return (a["confirmations"] == b["confirmations"]
            and a["requiredDVNCount"] == b["requiredDVNCount"]
            and a["optionalDVNCount"] == b["optionalDVNCount"]
            and a["optionalDVNThreshold"] == b["optionalDVNThreshold"]
            and [x.lower() for x in a["requiredDVNs"]] == [x.lower() for x in b["requiredDVNs"]]
            and [x.lower() for x in a["optionalDVNs"]] == [x.lower() for x in b["optionalDVNs"]])


def show_uln(uln):
    return (f"confs={uln['confirmations']} required={uln['requiredDVNCount']} "
            f"optional={uln['optionalDVNCount']}/{uln['optionalDVNThreshold']} "
            f"[{', '.join(uln['requiredDVNs'])}]" + (f" opt[{', '.join(uln['optionalDVNs'])}]" if uln["optionalDVNs"] else ""))


def pack_multisend(txs):
    packed = ""
    for tx in txs:
        data = tx["data"].removeprefix("0x")
        packed += "00" + tx["to"].lower().removeprefix("0x") + gub.word(0) + gub.word(len(data) // 2) + data
    return "0x" + packed


# ---------------------------------------------------------------- live reads

def oft_routes(registry, src, dst, tokens):
    """(token, local oft, expected remote peer as bytes32, remote oft) for every token asked for."""
    src_ofts = registry.get(src["chainid"], registry["default"])
    dst_ofts = registry.get(dst["chainid"], registry["default"])
    routes = []
    for token in tokens:
        index = gub.TOKENS.index(token)
        routes.append((token, gub.checksum(src_ofts[index]), gub.address_peer(dst_ofts[index]), gub.checksum(dst_ofts[index])))
    return routes


def read_address_call(rpc, to, selector, *words):
    return gub.checksum(gub.read_address(rpc.call(to, selector + "".join(words))))


def nonces(sender_rpc, sender, receiver_rpc, receiver, sender_oft, receiver_oft):
    """(sent, committed) for one route: the sender's outbound nonce, and the receiver's inbound nonce, the last
    nonce up to which every packet is committed (or delivered) on the receiver's endpoint. Committed is read
    first, so a packet sent and committed between the two reads cannot make sent smaller than committed."""
    committed = gub.read_word(receiver_rpc.call(receiver["endpoint"], SEL_INBOUND_NONCE + gub.address_word(receiver_oft)
                                                + gub.word(sender["eid"]) + gub.address_word(sender_oft)), 0)
    sent = gub.read_word(sender_rpc.call(sender["endpoint"], SEL_OUTBOUND_NONCE + gub.address_word(sender_oft)
                                         + gub.word(receiver["eid"]) + gub.address_word(receiver_oft)), 0)
    return sent, committed


def plan_chain(rpc, peer_rpc, registry, src, dst, step, tokens, hop_num_dvns):
    """The calls one end of the lane needs for this step, after checking every route.
    Returns (txs, notes, warnings); a warning does not stop the batch from being written."""
    lib = src[STEPS[step]["lib_key"]]
    desired = desired_uln(src["chainid"], dst["chainid"], step)
    safe = gub.checksum(src["delegate"])
    if step == "send":
        check_confirmations(src["chainid"], dst["chainid"])
        pairs = dvn_pairs(src["chainid"], dst["chainid"])  # src sends, dst receives
    else:
        check_confirmations(dst["chainid"], src["chainid"])
        pairs = dvn_pairs(dst["chainid"], src["chainid"])  # dst sends, src receives
    txs, notes, blocked, pending = [], [], {}, []
    for token, oft, expected_peer, remote_oft in oft_routes(registry, src, dst, tokens):
        peer = "0x" + rpc.call(oft, gub.SEL_PEERS + gub.word(dst["eid"])).hex()
        if int(peer, 16) == 0:
            notes.append(f"  {token:8} {oft}: peer 0 toward {dst['eid']}, route retired, skipped")
            continue
        if peer.lower() != expected_peer.lower():
            raise NeedsReview(f"{token} {oft}: peer {peer} toward {dst['eid']}, expected {expected_peer}")
        delegate = read_address_call(rpc, src["endpoint"], SEL_DELEGATES, gub.address_word(oft))
        if delegate.lower() != safe.lower():
            raise NeedsReview(f"{token} {oft}: endpoint delegate {delegate}, expected the Safe {safe}")
        if step == "send":
            in_use = read_address_call(rpc, src["endpoint"], gub.SEL_GET_SEND_LIBRARY, gub.address_word(oft), gub.word(dst["eid"]))
        else:
            in_use = gub.checksum(gub.read_address(rpc.call(
                src["endpoint"], gub.SEL_GET_RECEIVE_LIBRARY + gub.address_word(oft) + gub.word(dst["eid"]))))
        if in_use.lower() != lib.lower():
            raise NeedsReview(f"{token} {oft}: {step} library toward {dst['eid']} is {in_use}, not {lib}")
        # The other end's library and config in force (getUlnConfig, merged with the default) for the other half
        # of this route: its receive config when this step sets a send config, and its send config otherwise.
        if step == "send":
            peer_kind, peer_selector, peer_lib_key = "receive", gub.SEL_GET_RECEIVE_LIBRARY, "receiveLib302"
        else:
            peer_kind, peer_selector, peer_lib_key = "send", gub.SEL_GET_SEND_LIBRARY, "sendLib302"
        peer_lib = gub.checksum(gub.read_address(peer_rpc.call(
            dst["endpoint"], peer_selector + gub.address_word(remote_oft) + gub.word(src["eid"]))))
        if peer_lib.lower() != dst[peer_lib_key].lower():
            raise NeedsReview(f"{token} {remote_oft} on {dst['chainid']}: {peer_kind} library toward {src['eid']} "
                              f"is {peer_lib}, not {dst[peer_lib_key]}")
        theirs = decode_uln(peer_rpc.call(
            dst[peer_lib_key], SEL_GET_ULN_CONFIG + gub.address_word(remote_oft) + gub.word(src["eid"])))
        problems = unmet(theirs, desired, pairs) if step == "send" else unmet(desired, theirs, pairs)
        if problems:
            blocked.setdefault(", ".join(problems), []).append(token)
        # getAppUlnConfig returns the struct itself (not the bytes getConfig wraps it in), unmerged with the default.
        current = decode_uln(rpc.call(lib, gub.SEL_GET_APP_ULN_CONFIG + gub.address_word(oft) + gub.word(dst["eid"])))
        if same_uln(current, desired):
            notes.append(f"  {token:8} {oft}: already {show_uln(desired)}, nothing to do")
            continue
        if step == "receive":
            # A packet commits under the receive config in force when it commits, so one the other end sent
            # before its send step, still uncommitted, would wait forever under a stricter config.
            in_force = decode_uln(rpc.call(lib, SEL_GET_ULN_CONFIG + gub.address_word(oft) + gub.word(dst["eid"])))
            if tightens(desired, in_force):
                sent, committed = nonces(peer_rpc, dst, rpc, src, remote_oft, oft)
                if sent > committed:
                    pending.append(f"{token} {sent - committed} from nonce {committed + 1}")
        config = encode_uln(desired)
        if not same_uln(decode_uln(bytes.fromhex(config[2:])), desired):
            raise RuntimeError("ULN config encoding does not round-trip")
        data = gub.calldata(SET_CONFIG_SIG, oft, lib, f"[({dst['eid']},{CONFIG_TYPE_ULN},{config})]")
        txs.append({"name": f"setConfig {token}", "to": gub.checksum(src["endpoint"]), "data": data})
        notes.append(f"  {token:8} {oft}: {show_uln(current)}\n  {'':8} {'':42}  -> {show_uln(desired)}")

    if hop_num_dvns is not None and src["chainid"] != FRAXTAL_CHAIN_ID:
        if hop_num_dvns != desired["requiredDVNCount"]:
            raise NeedsReview(f"--hop-num-dvns {hop_num_dvns} differs from the lane's {desired['requiredDVNCount']} required DVNs")
        if rpc.code(REMOTE_HOP_V2) in ("0x", "0x0", None):
            raise NeedsReview(f"no RemoteHopV2 at {REMOTE_HOP_V2} on {src['chainid']}")
        remote = "0x" + rpc.call(REMOTE_HOP_V2, SEL_REMOTE_HOP + gub.word(FRAXTAL_EID)).hex()
        if remote.lower() != gub.address_peer(FRAXTAL_HOP_V2).lower():
            raise NeedsReview(f"RemoteHopV2 on {src['chainid']} points to {remote} for Fraxtal, not {FRAXTAL_HOP_V2}")
        if gub.read_word(rpc.call(REMOTE_HOP_V2, SEL_HAS_ROLE + DEFAULT_ADMIN_ROLE[2:] + gub.address_word(safe)), 0) != 1:
            raise NeedsReview(f"{safe} lacks DEFAULT_ADMIN_ROLE on RemoteHopV2 {REMOTE_HOP_V2}")
        current_num = gub.read_word(rpc.call(REMOTE_HOP_V2, SEL_NUM_DVNS), 0)
        if current_num == hop_num_dvns:
            notes.append(f"  RemoteHopV2 {REMOTE_HOP_V2}: numDVNs already {hop_num_dvns}")
        else:
            txs.append({"name": "setNumDVNs", "to": gub.checksum(REMOTE_HOP_V2), "data": gub.calldata("setNumDVNs(uint32)", hop_num_dvns)})
            notes.append(f"  RemoteHopV2 {REMOTE_HOP_V2}: numDVNs {current_num} -> {hop_num_dvns}")
    warnings = []
    for problems, affected in blocked.items():
        if step == "send":
            warnings.append(f"{dst['chainid']} requires {problems} for packets from {src['chainid']} that this send "
                            f"config does not provide ({', '.join(affected)}): execute {dst['chainid']}'s receive step first")
        else:
            warnings.append(f"packets from {dst['chainid']} do not get {problems} yet ({', '.join(affected)}): "
                            f"execute this batch only after {dst['chainid']}'s send step has executed and everything "
                            f"{dst['chainid']} sent before it has committed (`--status`); run this step again then, "
                            f"without --write")
    if pending:
        warnings.append(f"{dst['chainid']} has packets for {src['chainid']} that are not committed yet ({', '.join(pending)}): "
                        f"any sent before {dst['chainid']}'s send step executed would not commit under this batch's "
                        f"config, so execute it once `--status` shows them committed")
    return txs, notes, warnings


def written_calls(path):
    """(chainId, [(to, data, value, operation)]) of a batch file; a missing field reads as None, so it differs."""
    try:
        doc = json.load(open(path))
        return doc.get("chainId"), [
            tuple(str(t[k]).lower() if t.get(k) is not None else None for k in ("to", "data", "value", "operation"))
            for t in doc["transactions"]]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def simulate(rpc, src, txs):
    """Each call from the Safe, then the batch as the Safe executes it (delegatecall into MultiSendCallOnly)."""
    safe = gub.checksum(src["delegate"])
    failures = []
    for tx in txs:
        try:
            rpc.call(tx["to"], tx["data"], sender=safe)
        except gub.Reverted as exc:
            failures.append(f"{tx['name']} from {safe} reverted: {exc}")
    if failures:
        return failures
    result = subprocess.run(
        ["cast", "call", "--rpc-url", rpc.url, "--from", safe, "--delegate", MULTISEND_CALL_ONLY,
         "multiSend(bytes)", pack_multisend(txs)],
        capture_output=True, text=True, cwd="/",
    )
    if result.returncode != 0:
        failures.append(f"multiSend via delegatecall from {safe} failed: {result.stderr.strip()}")
    return failures


# ---------------------------------------------------------------- status and packet checks

def status(chains, registry, lane, tokens):
    """Per direction: the source's send config and the destination's receive config (the two that govern
    it) against the desired ones, and how many packets the destination has not committed yet."""
    rpcs = {cid: gub.Rpc(chains[cid]["RPC"]) for cid in lane}
    for src_id, dst_id in (lane, lane[::-1]):
        src, dst = chains[src_id], chains[dst_id]
        print(f"\n{src_id} -> {dst_id}")
        for token, oft, expected_peer, remote_oft in oft_routes(registry, src, dst, tokens):
            peer = "0x" + rpcs[src_id].call(oft, gub.SEL_PEERS + gub.word(dst["eid"])).hex()
            if int(peer, 16) == 0:
                print(f"  {token:8} retired (peer 0)")
                continue
            if peer.lower() != expected_peer.lower():
                print(f"  {token:8} peer {peer}, expected {expected_peer}: not read")
                continue
            line = [f"  {token:8}"]
            for chain_id, chain, lib_key, app, eid, step, desired in (
                (src_id, src, "sendLib302", oft, dst["eid"], "send", desired_uln(src_id, dst_id, "send")),
                (dst_id, dst, "receiveLib302", remote_oft, src["eid"], "receive", desired_uln(dst_id, src_id, "receive")),
            ):
                current = decode_uln(rpcs[chain_id].call(chain[lib_key], gub.SEL_GET_APP_ULN_CONFIG + gub.address_word(app) + gub.word(eid)))
                line.append(f"{chain_id} {step}: {'NEW' if same_uln(current, desired) else 'old'} "
                            f"({current['requiredDVNCount']} DVNs, {current['confirmations']} confs)")
            sent, committed = nonces(rpcs[src_id], src, rpcs[dst_id], dst, oft, remote_oft)
            line.append(f"sent {sent}, committed on {dst_id} {committed}, not committed {sent - committed}"
                        + (f" (first nonce {committed + 1})" if sent > committed else ""))
            print("  ".join(line))
    print("\nAdding a DVN: the receive step on a chain waits until the other chain's send step has executed (its send"
          "\nreads NEW on every route into the chain) and everything sent before it has committed: 'committed on' has"
          "\nreached the 'sent' number read right after that send step executed, or a reading taken after it shows"
          "\n'not committed 0'. Removing a DVN: the receive step goes first, without waiting for the send step.")


def packet(chains, lane, spec):
    """What the source paid for the packet a transaction sent, and which DVNs have verified it on the destination.

    ReceiveUln302 deletes the entries of the receive config's DVNs when it commits a packet, so after a commit
    only a DVN outside the receive config (the one the receive step adds, before that step) keeps its entry."""
    src_id, _, tx_hash = spec.partition(":")
    src_id = int(src_id)
    if src_id not in lane:
        raise SystemExit(f"--packet chain {src_id} is not on the lane {lane}")
    dst_id = lane[1] if src_id == lane[0] else lane[0]
    src, dst = chains[src_id], chains[dst_id]
    receipt = gub.Rpc(src["RPC"])._post("eth_getTransactionReceipt", [tx_hash])
    if not receipt:
        raise SystemExit(f"no receipt for {tx_hash} on {src_id} from {src['RPC']} "
                         f"(some nodes prune old receipts: try another one with RPC_URL_{src_id})")
    dst_rpc = gub.Rpc(dst["RPC"])
    pairs = dvn_pairs(src_id, dst_id)
    need = desired_uln(dst_id, src_id, "receive")["confirmations"]
    found, fees_by_lib = 0, {}
    for log in receipt["logs"]:
        topic = log["topics"][0].lower() if log["topics"] else ""
        data = bytes.fromhex(log["data"][2:])
        if topic == TOPIC_DVN_FEE_PAID:
            # The send library emits it inside the endpoint's send(), so before that packet's PacketSent.
            dvns = abi_address_array(data, 0) + abi_address_array(data, 1)
            fees_by_lib[log["address"].lower()] = dict(zip((d.lower() for d in dvns), abi_array(data, 2)))
            continue
        if log["address"].lower() != src["endpoint"].lower() or topic != TOPIC_PACKET_SENT:
            continue
        send_lib = gub.checksum(gub.read_address(data, 2))
        paid = fees_by_lib.pop(send_lib.lower(), None)
        raw = bytes.fromhex(gub.read_bytes(data)[2:])
        header, body = raw[:81], raw[81:]
        nonce = int.from_bytes(header[1:9], "big")
        packet_src_eid = int.from_bytes(header[9:13], "big")
        sender = "0x" + header[13:45].hex()
        packet_dst_eid = int.from_bytes(header[45:49], "big")
        receiver = gub.checksum("0x" + header[49 + 12:81].hex())
        if packet_dst_eid != dst["eid"]:
            continue
        found += 1
        header_hash = gub.cast("keccak", "0x" + header.hex())
        payload_hash = gub.cast("keccak", "0x" + body.hex())
        print(f"packet nonce {nonce}, {packet_src_eid} -> {packet_dst_eid}, guid 0x{body[:32].hex()}")
        print(f"  sender {gub.checksum('0x' + sender[-40:])}, receiver {receiver}")

        stored = "0x" + dst_rpc.call(dst["endpoint"], SEL_INBOUND_PAYLOAD_HASH + gub.address_word(receiver) + gub.word(src["eid"]) + sender[2:] + gub.word(nonce)).hex()
        lazy = gub.read_word(dst_rpc.call(dst["endpoint"], SEL_LAZY_INBOUND_NONCE + gub.address_word(receiver) + gub.word(src["eid"]) + sender[2:]), 0)
        if int(stored, 16) == (1 << 256) - 1:
            state, committed = "nilified by the OApp (can be verified again)", False
        elif lazy >= nonce and int(stored, 16) == 0:
            state, committed = "delivered (lzReceive executed), or skipped or burnt by the OApp", True
        elif stored.lower() == payload_hash.lower():
            state, committed = "committed, waiting for lzReceive", True
        else:
            state, committed = "not committed yet", False

        receive_lib = gub.checksum(gub.read_address(dst_rpc.call(
            dst["endpoint"], gub.SEL_GET_RECEIVE_LIBRARY + gub.address_word(receiver) + gub.word(src["eid"]))))
        if receive_lib.lower() != dst["receiveLib302"].lower():
            print(f"  receive library on {dst_id} is {receive_lib}, not ReceiveUln302: DVN entries not read")
            print(f"  endpoint on {dst_id}: {state}")
            continue
        current = decode_uln(dst_rpc.call(receive_lib, SEL_GET_ULN_CONFIG + gub.address_word(receiver) + gub.word(src["eid"])))
        in_config = {a.lower() for a in current["requiredDVNs"] + current["optionalDVNs"]}
        print(f"  receive config on {dst_id}: {show_uln(current)}")
        if paid is None:
            print(f"  no DVNFeePaid from the send library {send_lib} for this packet")

        verified, cleared = {}, False
        for key, (src_dvn, dst_dvn) in sorted(pairs.items(), key=lambda item: int(item[1][1], 16)):
            lookup = dst_rpc.call(receive_lib, SEL_HASH_LOOKUP + header_hash[2:] + payload_hash[2:] + gub.address_word(dst_dvn))
            submitted, confs = gub.read_word(lookup, 0), gub.read_word(lookup, 1)
            # A DVN the source did not pay was not asked to verify; its missing entry was never there.
            asked = paid is None or src_dvn.lower() in paid
            if submitted:
                verified[key] = confs >= need
                text = f"verified, {confs} confirmations" + ("" if confs >= need else f", fewer than the {need} needed")
            elif committed and asked and dst_dvn.lower() in in_config:
                cleared = True
                text = "no entry, cleared at commit if it was in the receive config then"
            elif committed:
                text = "no verification recorded"
            else:
                text = "not verified yet"
            if paid is not None:
                fee = paid.get(src_dvn.lower())
                text += f"; source paid {fee / 1e18:.6f}" if fee is not None else "; not paid by the source"
            print(f"  {key:10} {dst_dvn}  {text}")
        known = {src_dvn.lower() for src_dvn, _ in pairs.values()}
        for address, fee in (paid or {}).items():
            if address not in known:
                print(f"  {'?':10} {gub.checksum(address)}  source paid {fee / 1e18:.6f}; not in config/dvn")
        if cleared:
            print("  (a commit deletes the entries of the receive config's DVNs: the commit is their proof)")
        print(f"  endpoint on {dst_id}: {state}")

        added = [key for key, (_, dst_dvn) in pairs.items() if dst_dvn.lower() not in in_config]
        if not added:
            print(f"  gate: the receive config on {dst_id} already requires the whole stack")
        elif paid is None or any(pairs[key][0].lower() not in paid for key in added):
            print(f"  gate: not a test packet, the source did not pay {', '.join(added)} (sent before {src_id}'s send step?)")
        elif all(verified.get(key) for key in added):
            print(f"  gate: OK for {src_id} -> {dst_id}: {', '.join(added)} verified it with at least {need} confirmations")
        else:
            waiting = [key for key in added if not verified.get(key)]
            print(f"  gate: WAITING, {', '.join(waiting)} has not verified it with {need} confirmations yet")
    if not found:
        raise SystemExit(f"no PacketSent toward eid {dst['eid']} in {tx_hash}")


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lane", required=True, help="the two chain ids of the lane, e.g. 252,5031")
    parser.add_argument("--step", choices=sorted(STEPS), help="which ULN library to configure on both ends")
    parser.add_argument("--tokens", default=",".join(gub.TOKENS), help="L0Constants token slots (default: all)")
    parser.add_argument("--hop-num-dvns", type=int, help="receive step: also set RemoteHopV2.numDVNs on the spoke end")
    parser.add_argument("--out-dir", help="folder under scripts/ops/fix/FixDVNs/generated/")
    parser.add_argument("--write", action="store_true", help="write the batches (default: dry run)")
    parser.add_argument("--status", action="store_true", help="read-only: configs in force and packets not yet committed")
    parser.add_argument("--packet", help="read-only: <chainId>:<txHash> of a send on the lane")
    args = parser.parse_args()

    lane = [int(x) for x in args.lane.split(",")]
    if len(lane) != 2 or lane[0] == lane[1]:
        parser.error("--lane takes two different chain ids")
    tokens = [t.strip().upper() for t in args.tokens.split(",") if t.strip()]
    if unknown := [t for t in tokens if t not in gub.TOKENS]:
        parser.error(f"unknown tokens {unknown}; slots are {gub.TOKENS}")
    if args.packet and not re.fullmatch(r"\d+:0x[0-9a-fA-F]{64}", args.packet):
        parser.error("--packet takes <chainId>:<txHash>")

    selectors_match()
    chains = gub.load_chains()
    registry = gub.load_registry()
    for cid in lane:
        if chains.get(cid, {}).get("kind") != "evm":
            parser.error(f"{cid} is not an EVM chain of L0Config")

    if args.status:
        status(chains, registry, lane, tokens)
        return 0
    if args.packet:
        packet(chains, lane, args.packet)
        return 0
    if not args.step or not args.out_dir:
        parser.error("--step and --out-dir are required to generate batches")
    if args.hop_num_dvns is not None and args.step != "receive":
        parser.error("--hop-num-dvns belongs to the receive step")

    out_dir = os.path.join(GENERATED_DIR, args.out_dir, "evm")
    rpcs = {cid: gub.Rpc(chains[cid]["RPC"]) for cid in lane}
    review, warnings, ready, stale, existing = [], [], [], [], []
    for src_id, dst_id in (lane, lane[::-1]):
        src, dst = chains[src_id], chains[dst_id]
        rpc = rpcs[src_id]
        name = f"{STEPS[args.step]['prefix']}-{src_id}-to-{dst_id}.json"
        path = os.path.join(out_dir, name)
        if os.path.exists(path):
            existing.append(path)
        print(f"\n{name}  (chain {src_id}, Safe {gub.checksum(src['delegate'])}, {STEPS[args.step]['lib_key']} {src[STEPS[args.step]['lib_key']]})")
        try:
            txs, notes, chain_warnings = plan_chain(rpc, rpcs[dst_id], registry, src, dst, args.step, tokens, args.hop_num_dvns)
        except NeedsReview as exc:
            review.append(f"{src_id} -> {dst_id}: {exc}")
            print(f"  NEEDS REVIEW: {exc}")
            continue
        print("\n".join(notes))
        for warning in chain_warnings:
            print(f"  WARNING: {warning}")
        warnings.extend(f"{src_id} -> {dst_id}: {w}" for w in chain_warnings)
        if not txs:
            print("  nothing to change")
            if os.path.exists(path):
                stale.append(path)
            continue
        failures = simulate(rpc, src, txs)
        if failures:
            review.extend(f"{src_id} -> {dst_id}: {f}" for f in failures)
            print("  SIMULATION FAILED:\n    " + "\n    ".join(failures))
            continue
        print(f"  {len(txs)} calls, each and the whole batch simulated from the Safe")
        if os.path.exists(path):
            if written_calls(path) == (src_id, [(t["to"].lower(), t["data"].lower(), "0", "0") for t in txs]):
                print(f"  same calls as {os.path.relpath(path, ROOT)}")
            elif args.write:
                print(f"  replaces {os.path.relpath(path, ROOT)}, whose calls differ")
            else:
                print(f"  DIFFERS from {os.path.relpath(path, ROOT)}")
                warnings.append(f"{src_id} -> {dst_id}: {os.path.relpath(path, ROOT)} differs from this run's calls "
                                "(other arguments, or live state moved): do not propose it until that is understood")
        ready.append((path, src_id, txs))

    if review:
        # Both ends of a step go out together: one end failing writes neither.
        print("\nNEEDS REVIEW, nothing was written:\n  " + "\n  ".join(review), file=sys.stderr)
        for path in existing:
            print(f"  {os.path.relpath(path, ROOT)} is from an earlier run and was not updated", file=sys.stderr)
        return 1
    if args.write:
        os.makedirs(out_dir, exist_ok=True)
        for path, src_id, txs in ready:
            gub.write_batch(path, src_id, txs)
            print(f"wrote {os.path.relpath(path, ROOT)}")
    elif ready:
        print("\ndry run: pass --write to write the batches")
    for path in stale:
        print(f"WARNING: nothing is left to change on its chain, so {os.path.relpath(path, ROOT)} (from an earlier run) "
              "is already in effect or out of date: do not propose it", file=sys.stderr)
    if warnings:
        print("\nWarnings:\n  " + "\n  ".join(warnings), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
