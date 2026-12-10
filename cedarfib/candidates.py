"""可共同修订的候选发布台。

候选（candidate）是钉在杉径卷某一代次上的协作修订：运营与变更工程师各自保存
自己的部分（part），服务端按规范前缀合并；同一前缀出现不同出口（含撤告）时
记为冲突，由签发者在签发快照中明确取舍。签发记录（signing）是不可变的版本
快照，发布只把该快照交给 ``Volume.commit``，因此候选之后再保存的新修订不会
混入本次发布。

持久化采用事件溯源：每个候选一个只追加的 JSONL 事件日志（一次保存一帧、
一帧一次 fsync），进程内保留合并后的聚合状态；签发记录另存为
``signings/sig-*.json``，发布回执仍由卷的 WAL 与 receipts 跨重启保留。
重启后重放候选日志并扫描签发记录，即可核对候选、签发内容与唯一回执。
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import uuid
from datetime import datetime, timezone

from .disk import atomic_file, sync_dir
from .encoding import decode, encode, fingerprint
from .errors import Fault
from .prefix import parse_prefix
from .release import parse_release
from .rules import read_edit

CANDIDATE_FORMAT = "cedar-candidate-1"
SIGNING_FORMAT = "cedar-signing-1"
BUNDLE_FORMAT = "cedar-candidate-bundle-1"
LOG_SUFFIX = ".log"

CANDIDATE_ID_RE = re.compile(r"cand-[a-f0-9]{16}\Z")
SIGNING_ID_RE = re.compile(r"sig-[a-f0-9]{20}\Z")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
PART_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
NAME_MAX = 32
CHANGE_LIMIT = 256
PART_LIMIT = 64


def now_ts():
    moment = datetime.now(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def new_candidate_id():
    return "cand-" + uuid.uuid4().hex[:16]


def new_save_id():
    return "sav-" + uuid.uuid4().hex[:16]


def outlet_key(outlet):
    """稳定的 JSON 可哈希键：撤告用空串表示。"""
    return "" if outlet is None else outlet


def normalize_changes(items):
    """校验并规范化变更，同一规范前缀在一次提交内去重（后值覆盖）。"""
    if not isinstance(items, list) or not 1 <= len(items) <= CHANGE_LIMIT:
        raise Fault(422, "size", f"每次保存应含 1 至 {CHANGE_LIMIT} 条前缀变更。")
    by_prefix = {}
    for item in items:
        edit = read_edit(item)
        by_prefix[edit.prefix.text] = edit
    return tuple(sorted(by_prefix.values(), key=lambda edit: edit.prefix))


def empty_state(cid, title, base, ts):
    return {"format": CANDIDATE_FORMAT, "id": cid, "title": title,
            "created_at": ts, "updated_at": ts, "base": base, "revision": 0,
            "parts": {}, "decisions": [], "saves": [], "revision_index": [],
            "revision_events": {}, "signings": [], "published": [],
            "save_requests": {}, "signing_requests": {}}


class CandidateBoard:
    def __init__(self, volume):
        self.volume = volume
        self.root = volume.root / "candidates"
        self.sign_dir = self.root / "signings"
        self.root.mkdir(parents=True, exist_ok=True)
        self.sign_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.states: dict[str, dict] = {}
        self._recover()

    # ------------------------------------------------------------- 持久化
    def _log_path(self, cid):
        return self.root / f"{cid}{LOG_SUFFIX}"

    def _signing_path(self, sid):
        return self.sign_dir / f"{sid}.json"

    @staticmethod
    def _write_json(path, doc):
        atomic_file(path, encode(doc))

    def _append_event(self, cid, event):
        path = self._log_path(cid)
        line = encode(event) + b"\n"
        created = not path.exists()
        with open(path, "ab") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        if created:
            sync_dir(self.root)

    def _read_log(self, cid):
        """读取事件日志；末尾不足一帧（写入时被强杀）可截断清理，中间坏帧拒绝。"""
        path = self._log_path(cid)
        if not path.exists():
            return []
        data = path.read_bytes()
        lines = data.splitlines(keepends=True)
        events = []
        good_end = 0
        for index, raw in enumerate(lines):
            try:
                event = decode(raw.strip())
            except (ValueError, RecursionError) as exc:
                if index != len(lines) - 1:
                    raise Fault(500, "candidate-state", "候选事件日志存在完整但损坏的帧。") from exc
                break  # 末尾残缺行，稍后截断
            events.append(event)
            good_end += len(raw)
        if good_end < len(data):
            with open(path, "r+b") as stream:
                stream.truncate(good_end)
                stream.flush()
                os.fsync(stream.fileno())
        return events

    @staticmethod
    def _read_signing_file(path):
        return decode(path.read_bytes())

    def _load_signing(self, sid):
        if not SIGNING_ID_RE.fullmatch(sid or ""):
            raise Fault(422, "signing", "签发标识格式不合法。")
        path = self._signing_path(sid)
        try:
            doc = self._read_signing_file(path)
        except FileNotFoundError:
            raise Fault(404, "signing", "找不到该签发记录。")
        except (ValueError, RecursionError) as exc:
            raise Fault(500, "signing-state", "签发记录内容无法解析。") from exc
        if doc.get("format") != SIGNING_FORMAT or doc.get("id") != sid:
            raise Fault(500, "signing-state", "签发记录格式或标识不一致。")
        return doc

    def _recover_signing_refs(self, state):
        """扫描签发文件，重建候选的签发/发布索引与重启后的锚点。"""
        receipts = []
        for path in sorted(self.sign_dir.glob("sig-*.json")):
            try:
                sig = decode(path.read_bytes())
            except (ValueError, OSError):
                continue
            if sig.get("format") != SIGNING_FORMAT or sig.get("candidate") != state["id"]:
                continue
            sid = sig["id"]
            if sid not in state["signings"]:
                state["signings"].append(sid)
            if sig.get("request"):
                state["signing_requests"][sig["request"]] = sid
            receipt = sig.get("receipt")
            if receipt:
                if not any(item.get("signing") == sid for item in state["published"]):
                    state["published"].append({"signing": sid,
                                               "candidate_revision": sig.get("candidate_revision"),
                                               "receipt": receipt,
                                               "at": sig.get("published_at")})
                receipts.append(receipt["revision"])
        if receipts:
            state["base"] = max(state["base"], max(receipts))

    def _apply(self, state, event):
        kind = event["kind"]
        state["updated_at"] = event["at"]
        rev = event["revision"]
        state["revision_index"].append({
            "revision": rev, "kind": kind, "at": event["at"],
            "author": event.get("author"), "key": event.get("key"),
            "save_id": event.get("save_id"), "based_on": event.get("based_on"),
            "base": event.get("base"), "count": len(event.get("changes", [])),
            "conflicts": event.get("conflicts", []), "decision": event.get("decision")})
        state["revision_events"][rev] = event
        state["revision"] = rev
        if kind == "create":
            state["title"] = event["title"]
            state["base"] = event["base"]
            state["created_at"] = event["at"]
        elif kind == "save":
            state["parts"][event["key"]] = {
                "key": event["key"], "author": event["author"], "name": event["name"],
                "save_id": event["save_id"], "at": event["at"], "revision": rev,
                "changes": event["part_changes"]}
            state["saves"].append(event["record"])
            if event.get("request"):
                state["save_requests"][event["request"]] = {
                    "save_id": event["save_id"], "digest": event["digest"], "key": event["key"]}
        elif kind == "resolve":
            state["decisions"].append(event["decision"])
            state["base"] = event["base"]
        elif kind == "rebase":
            state["base"] = event["base"]

    def _replay(self, cid):
        events = self._read_log(cid)
        if not events or events[0].get("kind") != "create":
            raise Fault(500, "candidate-state", "候选事件日志缺少创建帧。")
        first = events[0]
        state = empty_state(cid, first.get("title", "候选发布"), first["base"], first["at"])
        for event in events:
            self._apply(state, event)
        self._recover_signing_refs(state)
        return state

    def _recover(self):
        for path in sorted(self.root.glob(f"cand-*{LOG_SUFFIX}")):
            cid = path.name[:-len(LOG_SUFFIX)]
            if CANDIDATE_ID_RE.fullmatch(cid):
                self.states[cid] = self._replay(cid)

    def _state(self, cid):
        if not CANDIDATE_ID_RE.fullmatch(cid or ""):
            raise Fault(422, "candidate", "候选标识格式不合法。")
        state = self.states.get(cid)
        if state is None:
            if not self._log_path(cid).exists():
                raise Fault(404, "candidate", "找不到该候选发布。")
            state = self._replay(cid)
            self.states[cid] = state
        return state

    # ------------------------------------------------------------- 合并视图
    @staticmethod
    def _claims_by_prefix(state):
        grouped = {}
        for key, part in state["parts"].items():
            for item in part.get("changes", []):
                text = parse_prefix(item["prefix"]).text
                grouped.setdefault(text, []).append({
                    "outlet": item["outlet"],
                    "key": key,
                    "author": part.get("name") or part.get("author") or key,
                    "save_id": part.get("save_id"),
                })
        return grouped

    @staticmethod
    def _claims_digest(claims):
        payload = [{"outlet": c["outlet"], "key": c["key"], "save_id": c["save_id"]}
                   for c in sorted(claims, key=lambda c: (c["key"], c["save_id"] or ""))]
        return fingerprint(encode(payload))

    def _entries(self, state):
        """把各部分合并为候选条目，识别冲突并套用仍有效的签发取舍。"""
        decisions = {d["prefix"]: d for d in state["decisions"]}
        entries = []
        for text, claims in self._claims_by_prefix(state).items():
            distinct = {}
            for claim in claims:
                distinct.setdefault(outlet_key(claim["outlet"]), []).append(claim)
            options = []
            for key, group in distinct.items():
                outlet = None if key == "" else key
                authors = sorted({c["author"] for c in group})
                options.append({"outlet": outlet,
                                "authors": authors,
                                "contributors": sorted({c["key"] for c in group}),
                                "submissions": len(group)})
            options.sort(key=lambda o: (o["outlet"] is None, o["outlet"] or ""))
            claim_digest = self._claims_digest(claims)
            entry = {
                "prefix": text,
                "family": parse_prefix(text).family,
                "outlet": None,
                "status": "merged",
                "options": options,
                "sources": sorted({c["author"] for c in claims}),
                "submissions": len(claims),
                "claims_digest": claim_digest,
                "decision": None,
            }
            decision = decisions.get(text)
            if len(options) > 1:
                entry["status"] = "conflict"
                entry["outlet"] = options[0]["outlet"]
                if decision is not None:
                    if decision.get("claims_digest") == claim_digest:
                        entry["status"] = "resolved"
                        entry["outlet"] = decision["outlet"]
                        entry["decision"] = {k: decision[k] for k in
                                              ("outlet", "signer", "at", "revision") if k in decision}
                    else:
                        entry["stale_decision"] = True
            else:
                entry["outlet"] = options[0]["outlet"]
                if decision is not None and decision.get("claims_digest") == claim_digest:
                    entry["decision"] = {k: decision[k] for k in
                                         ("outlet", "signer", "at", "revision") if k in decision}
            entries.append(entry)
        entries.sort(key=lambda e: parse_prefix(e["prefix"]))
        return entries

    @staticmethod
    def _snapshot_changes(entries):
        return [{"prefix": e["prefix"], "outlet": e["outlet"]}
                for e in entries if e["status"] in ("merged", "resolved")]

    def _drift(self, entries, view, volume_revision):
        drift = []
        for entry in entries:
            live = view.version(parse_prefix(entry["prefix"]))
            live_outlet = live.outlet if live is not None else None
            if live_outlet != entry["outlet"]:
                drift.append({"prefix": entry["prefix"], "want": entry["outlet"],
                              "live": live_outlet,
                              "live_revision": live.revision if live is not None else None,
                              "volume_revision": volume_revision,
                              "kind": "missing" if live is None and entry["outlet"] is not None
                                      else "withdraw-pending" if entry["outlet"] is None
                                      else "outlet-drift"})
        return drift

    def _signing_summary(self, sig):
        return {"id": sig["id"], "candidate": sig["candidate"],
                "candidate_revision": sig["candidate_revision"], "base": sig["base"],
                "signer": sig["signer"], "created_at": sig["created_at"],
                "digest": sig["digest"], "count": len(sig["changes"]),
                "status": sig["status"], "receipt": sig.get("receipt"),
                "published_at": sig.get("published_at"),
                "decisions": sig.get("decisions", {})}

    def _wire(self, state, *, with_drift=True):
        entries = self._entries(state)
        volume_revision = self.volume.current_revision()
        drift = self._drift(entries, self.volume.current_view(), volume_revision) if with_drift else []
        signings = []
        for sid in state["signings"]:
            try:
                signings.append(self._signing_summary(self._load_signing(sid)))
            except Fault:
                continue
        signings.sort(key=lambda s: (s["created_at"], s["id"]))
        return {
            "format": CANDIDATE_FORMAT,
            "id": state["id"],
            "title": state["title"],
            "created_at": state["created_at"],
            "updated_at": state["updated_at"],
            "base": state["base"],
            "revision": state["revision"],
            "volume_revision": volume_revision,
            "review_required": volume_revision != state["base"],
            "drift": drift,
            "parts": [dict(part) for key, part in sorted(state["parts"].items())],
            "entries": entries,
            "conflicts": [e for e in entries if e["status"] == "conflict"],
            "revisions": list(reversed(state["revision_index"])),
            "saves": list(reversed(state["saves"])),
            "decisions": list(reversed(state["decisions"])),
            "signings": signings,
            "published": list(reversed(state["published"])),
            "counts": {"parts": len(state["parts"]), "entries": len(entries),
                       "conflicts": len([e for e in entries if e["status"] == "conflict"]),
                       "signings": len(signings)},
        }

    # ------------------------------------------------------------- 创建/列表
    def create(self, data):
        with self.lock:
            title = data.get("title", "双栈前缀候选发布")
            if title is not None and (not isinstance(title, str) or not 1 <= len(title.strip()) <= 80):
                raise Fault(422, "title", "候选标题须为 1 至 80 个字符。")
            title = (title or "双栈前缀候选发布").strip()
            base = data.get("base")
            if base is None:
                base = self.volume.current_revision()
            if type(base) is not int or base < 0 or base != self.volume.current_revision():
                raise Fault(409, "base-fence",
                            "新建候选的锚定代次须等于卷现行代次，请刷新后重试。",
                            revision=self.volume.current_revision())
            cid = new_candidate_id()
            ts = now_ts()
            state = empty_state(cid, title, base, ts)
            event = {"kind": "create", "revision": 0, "at": ts, "title": title, "base": base}
            self._append_event(cid, event)
            self._apply(state, event)
            self.states[cid] = state
            return 201, {"candidate": self._wire(state), "created": True}

    def list(self, data):
        with self.lock:
            items = []
            for cid, state in self.states.items():
                entries = self._entries(state)
                items.append({"id": cid, "title": state["title"],
                              "base": state["base"], "revision": state["revision"],
                              "updated_at": state["updated_at"], "created_at": state["created_at"],
                              "parts": len(state["parts"]), "entries": len(entries),
                              "conflicts": len([e for e in entries if e["status"] == "conflict"]),
                              "signings": len(state["signings"]),
                              "published": len(state["published"])})
            items.sort(key=lambda item: item["updated_at"], reverse=True)
            return 200, {"candidates": items, "volume_revision": self.volume.current_revision()}

    def get(self, data):
        with self.lock:
            return 200, {"candidate": self._wire(self._state(data.get("id")))}

    def signing_get(self, data):
        with self.lock:
            return 200, {"signing": self._load_signing(data.get("id"))}

    # ----------------------------------------------------------------- 保存
    def save(self, data):
        with self.lock:
            cid = data.get("candidate")
            observed = data.get("revision")
            if type(observed) is not int or observed < 0:
                raise Fault(422, "revision", "保存须携带页面观察到的候选版本号。")
            author = data.get("author")
            if not isinstance(author, str) or not author.strip() or len(author.strip()) > NAME_MAX:
                raise Fault(422, "author", "须填写 1 至 32 字符的保存者标识。")
            author = author.strip()
            name = data.get("name")
            if name is not None and (not isinstance(name, str) or len(name.strip()) > NAME_MAX):
                raise Fault(422, "author", "保存者名称最长 32 字符。")
            name = (name or author).strip()
            part = data.get("part")
            if part is not None and (not isinstance(part, str) or not PART_KEY_RE.fullmatch(part)):
                raise Fault(422, "part", "部分标识须为 1 至 32 位字母、数字、下划线或短横线。")
            key = part if part else (author if PART_KEY_RE.fullmatch(author)
                                     else "a-" + hashlib.sha1(author.encode("utf-8")).hexdigest()[:12])
            request = data.get("request")
            if request is not None and (not isinstance(request, str) or not TOKEN_RE.fullmatch(request)):
                raise Fault(422, "request", "保存请求标识格式不合法。")
            edits = normalize_changes(data.get("changes"))
            submitted_wires = [e.wire() for e in edits]
            submitted_digest = fingerprint(encode(submitted_wires))

            state = self._state(cid)
            if key not in state["parts"] and len(state["parts"]) >= PART_LIMIT:
                raise Fault(422, "part-limit", f"每个候选最多 {PART_LIMIT} 个不同部分。")
            if request and request in state["save_requests"]:
                old = state["save_requests"][request]
                if old["digest"] != submitted_digest or old["key"] != key:
                    raise Fault(409, "request-reused",
                                "这个保存请求标识已提交过其他内容。", save=old["save_id"])
                save_record = next(s for s in state["saves"] if s["id"] == old["save_id"])
                return 200, {"save": save_record, "repeated": True,
                             "candidate": self._wire(state)}

            save_id = new_save_id()
            ts = now_ts()
            new_revision = state["revision"] + 1
            part_record = {"key": key, "author": author, "name": name, "save_id": save_id,
                          "at": ts, "revision": new_revision, "changes": submitted_wires}
            state["parts"][key] = part_record
            entries = self._entries(state)
            snapshot = self._snapshot_changes(entries)
            conflicts = [e["prefix"] for e in entries if e["status"] == "conflict"]
            record = {"id": save_id, "request": request, "key": key, "author": name,
                      "at": ts, "revision": new_revision, "based_on": observed,
                      "count": len(edits), "prefixes": [e.prefix.text for e in edits],
                      "merged_entries": len(snapshot), "conflicts": len(conflicts),
                      "conflict_prefixes": conflicts}
            event = {"kind": "save", "revision": new_revision, "at": ts, "author": author,
                    "name": name, "key": key, "save_id": save_id, "request": request,
                    "digest": submitted_digest, "based_on": observed, "base": state["base"],
                    "part_changes": submitted_wires, "record": record,
                    "changes": snapshot, "conflicts": conflicts}
            self._append_event(cid, event)
            self._apply(state, event)
            return 201, {"save": record, "repeated": False,
                         "moved": observed != new_revision - 1 and observed != new_revision,
                         "candidate": self._wire(state)}

    # ------------------------------------------------------------- 冲突取舍
    def resolve(self, data):
        with self.lock:
            cid = data.get("candidate")
            revision = data.get("revision")
            if type(revision) is not int or revision < 0:
                raise Fault(422, "revision", "须携带候选版本号。")
            signer = self._signer(data)
            prefix = parse_prefix(data.get("prefix"))
            outlet = self._choice_outlet(data.get("choice"))
            state = self._state(cid)
            self._find_revision(state, revision)
            entries = self._entries(state)
            if not any(e["prefix"] == prefix.text for e in entries):
                raise Fault(422, "prefix", "该前缀不在候选合并结果中，无需取舍。")
            claims_digest = next(e["claims_digest"] for e in entries if e["prefix"] == prefix.text)
            ts = now_ts()
            new_revision = state["revision"] + 1
            decision = {"prefix": prefix.text, "outlet": outlet, "signer": signer,
                        "at": ts, "revision": new_revision, "claims_digest": claims_digest}
            state["decisions"].append(decision)
            entries = self._entries(state)
            snapshot = self._snapshot_changes(entries)
            conflicts = [e["prefix"] for e in entries if e["status"] == "conflict"]
            event = {"kind": "resolve", "revision": new_revision, "at": ts, "author": signer,
                     "based_on": revision, "base": state["base"], "decision": decision,
                     "changes": snapshot, "conflicts": conflicts}
            self._append_event(cid, event)
            self._apply(state, event)
            return 201, {"decision": decision, "candidate": self._wire(state)}

    @staticmethod
    def _choice_outlet(choice):
        if not isinstance(choice, dict) or set(choice) not in ({"outlet"}, {"withdraw"},
                                                               {"outlet", "note"}):
            raise Fault(422, "choice", "取舍须为 {\"outlet\": \"出口\"} 或 {\"withdraw\": true}。")
        if "withdraw" in choice:
            if choice["withdraw"] is not True:
                raise Fault(422, "choice", "撤告取舍须显式为 true。")
            return None
        return read_edit({"prefix": "0.0.0.0/0", "outlet": choice["outlet"]}).outlet

    @staticmethod
    def _signer(data):
        signer = data.get("signer", "签发者")
        if not isinstance(signer, str) or not signer.strip() or len(signer.strip()) > NAME_MAX:
            raise Fault(422, "signer", "签发者名称须为 1 至 32 字符。")
        return signer.strip()

    @staticmethod
    def _find_revision(state, revision):
        event = state["revision_events"].get(revision)
        if event is None:
            raise Fault(404, "candidate-revision", f"候选不存在版本 r{revision}。",
                        revision=state["revision"])
        return event

    # ----------------------------------------------------------------- 签发
    def sign(self, data):
        with self.lock:
            cid = data.get("candidate")
            revision = data.get("revision")
            if type(revision) is not int or revision < 0:
                raise Fault(422, "revision", "签发须指定要确认的候选版本号。")
            signer = self._signer(data)
            request = data.get("request")
            if request is not None and (not isinstance(request, str) or not TOKEN_RE.fullmatch(request)):
                raise Fault(422, "request", "签发请求标识格式不合法。")
            inline = data.get("decisions", {})
            if inline is None:
                inline = {}
            if not isinstance(inline, dict):
                raise Fault(422, "decisions", "取舍须以前缀为键、出口（或 null 撤告）为值。")

            state = self._state(cid)
            snap = self._find_revision(state, revision)

            # 校验显式取舍：只能针对该快照中出现或处于冲突的前缀。
            snap_prefixes = {item["prefix"] for item in snap.get("changes", [])}
            conflict_prefixes = set(snap.get("conflicts", []))
            normalized_inline = {}
            for raw_prefix, raw_outlet in inline.items():
                prefix = parse_prefix(raw_prefix)
                if prefix.text not in snap_prefixes | conflict_prefixes:
                    raise Fault(422, "decisions", "取舍只能针对候选中出现的前缀。",
                                prefix=prefix.text)
                outlet = raw_outlet
                if outlet is not None:
                    outlet = read_edit({"prefix": prefix.text, "outlet": outlet}).outlet
                normalized_inline[prefix.text] = outlet

            # 该签发快照自身记录的冲突必须全部由签发者在本次明确取舍。
            missing = sorted(conflict_prefixes - set(normalized_inline))
            if missing:
                raise Fault(409, "conflict-unresolved",
                            "候选仍有同一前缀的相互冲突，签发者须逐项明确取舍。",
                            conflicts=[{"prefix": p} for p in missing])

            # 应用取舍到本次不可变签发快照（冲突前缀原本不在合并变更内）。
            by_prefix = {item["prefix"]: dict(item) for item in snap["changes"]}
            for text, outlet in normalized_inline.items():
                by_prefix[text] = {"prefix": text, "outlet": outlet}
            changes = [by_prefix[text] for text in sorted(by_prefix,
                       key=lambda t: parse_prefix(t))]

            base = self.volume.current_revision()
            digest = fingerprint(encode(changes))
            content_key = fingerprint(encode({"candidate": cid, "revision": revision,
                                              "base": base, "changes": changes}))[:20]
            sid = "sig-" + content_key

            if request and request in state["signing_requests"]:
                old_sid = state["signing_requests"][request]
                old = self._load_signing(old_sid)
                if old["digest"] != digest or old["candidate_revision"] != revision:
                    raise Fault(409, "request-reused",
                                "这个签发请求标识已确认了其他内容。", signing=old_sid)
                return 200, {"signing": old, "repeated": True}

            path = self._signing_path(sid)
            if path.exists():
                old = self._load_signing(sid)
                if request:
                    state["signing_requests"][request] = sid
                if sid not in state["signings"]:
                    state["signings"].append(sid)
                return 200, {"signing": old, "repeated": True}

            ts = now_ts()
            sig = {"format": SIGNING_FORMAT, "id": sid, "candidate": cid,
                   "candidate_revision": revision, "base": base, "signer": signer,
                   "request": request, "created_at": ts,
                   "decisions": {p: o for p, o in normalized_inline.items()},
                   "changes": changes, "digest": digest,
                   "status": "signed", "receipt": None, "published_at": None}
            self._write_json(path, sig)
            state["signings"].append(sid)
            if request:
                state["signing_requests"][request] = sid
            return 201, {"signing": sig, "repeated": False}

    # ----------------------------------------------------------------- 发布
    def publish(self, data):
        with self.lock:
            sid = data.get("signing")
            sig = self._load_signing(sid)
            state = self._state(sig["candidate"])
            if sig.get("receipt"):
                return 200, {"signing": sig, "receipt": sig["receipt"], "repeated": True}

            # 走卷的原子发布栅栏与持久回执；请求标识由签发标识确定性派生，
            # 误重送、重启后重试都返回同一条发布回执。
            release = parse_release({"base": sig["base"],
                                     "request": "cand-" + sig["id"][4:],
                                     "changes": sig["changes"]})
            receipt_wire, repeated = self.volume.commit(release)

            ts = now_ts()
            sig["status"] = "published"
            sig["receipt"] = receipt_wire
            sig["published_at"] = ts
            self._write_json(self._signing_path(sid), sig)

            if not any(item.get("signing") == sid for item in state["published"]):
                state["published"].append({"signing": sid,
                                          "candidate_revision": sig["candidate_revision"],
                                          "receipt": receipt_wire, "at": ts})
            # 本候选自己的发布推进了卷代次：把复核锚点前移到新现行代次，
            # 这样只有外部推进才会触发复核提示。
            state["base"] = receipt_wire["revision"]
            return 201 if not repeated else 200, {
                "signing": sig, "receipt": receipt_wire, "repeated": bool(repeated)}

    # ----------------------------------------------------------------- 复核
    def rebase(self, data):
        with self.lock:
            cid = data.get("candidate")
            revision = data.get("revision")
            signer = self._signer(data)
            if type(revision) is not int or revision < 0:
                raise Fault(422, "revision", "复核须携带候选版本号。")
            state = self._state(cid)
            self._find_revision(state, revision)
            volume_revision = self.volume.current_revision()
            entries = self._entries(state)
            snapshot = self._snapshot_changes(entries)
            conflicts = [e["prefix"] for e in entries if e["status"] == "conflict"]
            ts = now_ts()
            new_revision = state["revision"] + 1
            event = {"kind": "rebase", "revision": new_revision, "at": ts,
                     "author": signer, "based_on": revision, "base": volume_revision,
                     "changes": snapshot, "conflicts": conflicts}
            self._append_event(cid, event)
            self._apply(state, event)
            return 201, {"rebased": True, "candidate": self._wire(state)}

    # ------------------------------------------------------------- JSON 交接
    def export(self, data):
        cid = data.get("id")
        with self.lock:
            state = self._state(cid)
            signings = [self._load_signing(sid) for sid in state["signings"]
                        if self._signing_path(sid).exists()]
            return 200, {"format": BUNDLE_FORMAT, "exported_at": now_ts(),
                          "candidate": {"id": state["id"], "title": state["title"],
                                        "created_at": state["created_at"]},
                          "events": self._read_log(cid), "signings": signings}

    def import_bundle(self, data):
        with self.lock:
            bundle = data if isinstance(data, dict) else {}
            if bundle.get("format") != BUNDLE_FORMAT or not isinstance(bundle.get("events"), list):
                raise Fault(422, "bundle", "须提交杉径候选 JSON 交接包。")
            events = bundle["events"]
            doc = bundle.get("candidate") or {}
            cid = doc.get("id")
            if not CANDIDATE_ID_RE.fullmatch(cid or "") or not events \
                    or events[0].get("kind") != "create":
                raise Fault(422, "bundle", "交接包内候选事件或标识不合法。")
            if self._log_path(cid).exists() or cid in self.states:
                raise Fault(409, "candidate-exists",
                            "该候选已在本卷存在，直接打开即可继续修订。", candidate=cid)
            for event in events:
                if isinstance(event, dict):
                    self._append_event(cid, event)
            state = self._replay(cid)
            self.states[cid] = state
            count = 0
            for sig in bundle.get("signings", []) or []:
                if isinstance(sig, dict) and SIGNING_ID_RE.fullmatch(sig.get("id") or "") and \
                        sig.get("format") == SIGNING_FORMAT:
                    self._write_json(self._signing_path(sig["id"]), sig)
                    count += 1
            self._recover_signing_refs(state)
            return 201, {"imported": cid, "signings": count, "events": len(events)}
