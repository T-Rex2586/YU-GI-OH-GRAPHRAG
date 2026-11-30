"""Pencarian entitas fuzzy/autocomplete dan pembangun sub-graf lokal (fallback saat Neo4j offline)."""

from __future__ import annotations

import difflib
import re
from typing import Any

CATEGORY_ORDER = [
    "Card",
    "Archetype",
    "Ruling",
    "CardFAQ",
    "PSCTRule",
    "GameConcept",
    "RuleChunk",
    "Format",
    "BanStatus",
    "Attribute",
    "MonsterRace",
    "CardType",
]


def normalize_search_text(text: str) -> str:
    """Normalisasi teks pencarian: huruf kecil, hapus tanda baca (-, :, \", /, ★, &) menjadi spasi."""
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def compact_search_text(text: str) -> str:
    """Normalisasi tanpa spasi untuk mencocokkan singkatan seperti 'sp' -> 'S:P' atau 'ddd' -> 'D/D/D'."""
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _ensure_search_index(local_data: dict[str, Any]) -> dict[str, Any]:
    """Membangun indeks pencarian entitas di memori sekali saja (<80ms untuk 14.704 kartu)."""
    cached = local_data.get("_graph_search_index")
    if cached is not None:
        return cached

    cards = local_data.get("cards") or []
    rulebook = local_data.get("rulebook") or []
    psct_rules = local_data.get("psct") or []

    card_entries: list[dict[str, Any]] = []
    archetype_counts: dict[str, int] = {}
    archetype_views: dict[str, int] = {}
    concept_counts: dict[str, int] = {}

    for c in cards:
        name = c["name"]
        norm = normalize_search_text(name)
        comp = compact_search_text(name)
        views = int(c.get("views", 0))
        arch = (c.get("archetype") or "").strip()
        card_entries.append(
            {
                "card": c,
                "name": name,
                "name_low": name.lower(),
                "norm": norm,
                "compact": comp,
                "tokens": set(norm.split()) if norm else set(),
                "arch_norm": normalize_search_text(arch) if arch else "",
                "views": views,
            }
        )
        if arch:
            archetype_counts[arch] = archetype_counts.get(arch, 0) + 1
            if views > archetype_views.get(arch, 0):
                archetype_views[arch] = views

        for cname in (c.get("psct") or {}).get("concepts") or []:
            if cname:
                concept_counts[cname] = concept_counts.get(cname, 0) + 1

    for rb in rulebook:
        for cname in rb.get("concepts") or []:
            if cname:
                concept_counts[cname] = concept_counts.get(cname, 0) + 5

    archetype_entries = [
        {
            "name": arch,
            "name_low": arch.lower(),
            "norm": normalize_search_text(arch),
            "compact": compact_search_text(arch),
            "tokens": set(normalize_search_text(arch).split()),
            "count": cnt,
            "views": archetype_views.get(arch, 0),
        }
        for arch, cnt in sorted(
            archetype_counts.items(),
            key=lambda kv: (archetype_views.get(kv[0], 0), kv[1]),
            reverse=True,
        )
    ]

    concept_entries = [
        {
            "name": cname,
            "name_low": cname.lower(),
            "norm": normalize_search_text(cname),
            "compact": compact_search_text(cname),
            "tokens": set(normalize_search_text(cname).split()),
            "count": cnt,
        }
        for cname, cnt in sorted(concept_counts.items(), key=lambda kv: kv[1], reverse=True)
    ]

    psct_entries = [
        {
            "rule": p,
            "id": p["id"],
            "name": p["name"],
            "name_low": p["name"].lower(),
            "norm": normalize_search_text(f"{p['name']} {p.get('pattern', '')}"),
            "compact": compact_search_text(p["name"]),
            "tokens": set(normalize_search_text(f"{p['name']} {p.get('pattern', '')}").split()),
        }
        for p in psct_rules
    ]

    index = {
        "cards": card_entries,
        "archetypes": archetype_entries,
        "concepts": concept_entries,
        "psct": psct_entries,
    }
    local_data["_graph_search_index"] = index
    return index


def _score_text_match(
    q_low: str,
    q_norm: str,
    q_compact: str,
    q_tokens: list[str],
    entry_low: str,
    entry_norm: str,
    entry_compact: str,
    entry_tokens: set[str],
) -> float:
    """Menghitung skor kecocokan teks (0 = tidak cocok, makin besar makin relevan)."""
    if not q_norm and not q_compact:
        return 0.0
    if entry_low == q_low:
        return 1000.0
    if entry_norm == q_norm or (len(q_compact) >= 2 and entry_compact == q_compact):
        return 960.0
    if entry_low.startswith(q_low) or entry_norm.startswith(q_norm):
        return 880.0 - min(40.0, len(entry_norm) * 0.4)
    if len(q_compact) >= 3 and entry_compact.startswith(q_compact):
        return 850.0 - min(40.0, len(entry_compact) * 0.4)
    if q_low in entry_low or (q_norm and q_norm in entry_norm):
        return 780.0 - min(40.0, len(entry_norm) * 0.3)
    if len(q_compact) >= 3 and q_compact in entry_compact:
        return 740.0 - min(40.0, len(entry_compact) * 0.3)

    if q_tokens:
        # Semua token kueri cocok utuh atau sebagai awalan kata (misal: "sky striker raye", "kash fenrir")
        exact_hits = sum(1 for qt in q_tokens if qt in entry_tokens)
        if exact_hits == len(q_tokens):
            return 700.0 - min(30.0, len(entry_tokens) * 2.0)

        prefix_hits = sum(
            1 for qt in q_tokens if any(et.startswith(qt) for et in entry_tokens)
        )
        if prefix_hits == len(q_tokens):
            return 640.0 - min(30.0, len(entry_tokens) * 2.0)

        if len(q_tokens) >= 2 and prefix_hits >= len(q_tokens) - 1:
            # Toleransi 1 kata typo pada nama multi-kata (misal: "barone de fleur")
            ratio = difflib.SequenceMatcher(None, q_norm, entry_norm).ratio()
            if ratio >= 0.72:
                return 520.0 + ratio * 80.0

    return 0.0


def suggest_graph_entities(
    query: str,
    local_data: dict[str, Any],
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Mengembalikan daftar saran autocomplete (Kartu, Archetype, Mekanik, PSCT) secara instan."""
    idx = _ensure_search_index(local_data)
    q_raw = (query or "").strip()

    if not q_raw:
        # Saran populer default saat kotak pencarian baru difokuskan
        defaults: list[dict[str, Any]] = []
        for entry in idx["cards"][:6]:
            c = entry["card"]
            arch_suffix = f" · {c['archetype']}" if c.get("archetype") else ""
            defaults.append(
                {
                    "kind": "card",
                    "name": c["name"],
                    "subtitle": f"{c.get('type', 'Card')}{arch_suffix}",
                    "image_url_small": c.get("image_url") or c.get("image_url_full", ""),
                    "ban_tcg": c.get("ban_tcg", "Unlimited"),
                }
            )
        for arch in idx["archetypes"][:2]:
            defaults.append(
                {
                    "kind": "archetype",
                    "name": arch["name"],
                    "subtitle": f"Archetype · {arch['count']} Kartu",
                    "image_url_small": "",
                    "ban_tcg": "",
                }
            )
        for conc in idx["concepts"][:2]:
            defaults.append(
                {
                    "kind": "concept",
                    "name": conc["name"],
                    "subtitle": "Game Mechanic / Rulebook Concept",
                    "image_url_small": "",
                    "ban_tcg": "",
                }
            )
        return defaults[:limit]

    q_low = q_raw.lower()
    q_norm = normalize_search_text(q_raw)
    q_compact = compact_search_text(q_raw)
    q_tokens = q_norm.split() if q_norm else []

    scored_non_cards: list[tuple[float, dict[str, Any]]] = []
    for arch in idx["archetypes"]:
        sc = _score_text_match(
            q_low, q_norm, q_compact, q_tokens,
            arch["name_low"], arch["norm"], arch["compact"], arch["tokens"],
        )
        if sc > 0:
            bonus = min(18.0, arch["views"] / 1_000_000.0)
            scored_non_cards.append(
                (
                    sc + bonus,
                    {
                        "kind": "archetype",
                        "name": arch["name"],
                        "subtitle": f"Archetype · {arch['count']} Kartu",
                        "image_url_small": "",
                        "ban_tcg": "",
                    },
                )
            )

    for conc in idx["concepts"]:
        sc = _score_text_match(
            q_low, q_norm, q_compact, q_tokens,
            conc["name_low"], conc["norm"], conc["compact"], conc["tokens"],
        )
        if sc > 0:
            scored_non_cards.append(
                (
                    sc + 5.0,
                    {
                        "kind": "concept",
                        "name": conc["name"],
                        "subtitle": "Game Mechanic / Rulebook Concept",
                        "image_url_small": "",
                        "ban_tcg": "",
                    },
                )
            )

    for p in idx["psct"]:
        sc = _score_text_match(
            q_low, q_norm, q_compact, q_tokens,
            p["name_low"], p["norm"], p["compact"], p["tokens"],
        )
        if sc > 0:
            scored_non_cards.append(
                (
                    sc,
                    {
                        "kind": "psct",
                        "name": p["name"],
                        "subtitle": f"PSCT Rule · {p['rule'].get('pattern', '')}",
                        "image_url_small": "",
                        "ban_tcg": "",
                    },
                )
            )

    scored_cards: list[tuple[float, dict[str, Any]]] = []
    for entry in idx["cards"]:
        sc = _score_text_match(
            q_low, q_norm, q_compact, q_tokens,
            entry["name_low"], entry["norm"], entry["compact"], entry["tokens"],
        )
        if sc == 0.0 and q_norm and entry["arch_norm"] and q_norm in entry["arch_norm"]:
            sc = 560.0
        if sc > 0:
            c = entry["card"]
            arch_suffix = f" · {c['archetype']}" if c.get("archetype") else ""
            popularity_bonus = min(25.0, entry["views"] / 500_000.0)
            scored_cards.append(
                (
                    sc + popularity_bonus,
                    {
                        "kind": "card",
                        "id": c["id"],
                        "name": c["name"],
                        "subtitle": f"{c.get('type', 'Card')}{arch_suffix}",
                        "image_url_small": c.get("image_url") or c.get("image_url_full", ""),
                        "ban_tcg": c.get("ban_tcg", "Unlimited"),
                    },
                )
            )

    # Fallback typo 1 kata jika belum ada hasil sama sekali
    if not scored_cards and not scored_non_cards and len(q_norm) >= 3:
        first_ch = q_norm[0]
        for entry in idx["cards"]:
            if not entry["norm"] or entry["norm"][0] != first_ch:
                continue
            ratio = difflib.SequenceMatcher(None, q_norm, entry["norm"]).ratio()
            if ratio >= 0.68:
                c = entry["card"]
                arch_suffix = f" · {c['archetype']}" if c.get("archetype") else ""
                scored_cards.append(
                    (
                        ratio * 500.0 + min(15.0, entry["views"] / 1_000_000.0),
                        {
                            "kind": "card",
                            "id": c["id"],
                            "name": c["name"],
                            "subtitle": f"{c.get('type', 'Card')}{arch_suffix}",
                            "image_url_small": c.get("image_url") or c.get("image_url_full", ""),
                            "ban_tcg": c.get("ban_tcg", "Unlimited"),
                        },
                    )
                )

    scored_cards.sort(key=lambda x: x[0], reverse=True)
    scored_non_cards.sort(key=lambda x: x[0], reverse=True)

    # Urutkan saran: tampilkan Kartu terpopuler lebih dulu, diikuti Archetype / Mekanik / PSCT relevan
    top_non_cards = [item for sc, item in scored_non_cards if sc >= 640.0][:2]
    card_quota = max(1, limit - len(top_non_cards))
    result_items: list[dict[str, Any]] = [item for _, item in scored_cards[:card_quota]]
    used_keys = {(it["kind"], it["name"]) for it in result_items}

    for item in top_non_cards:
        key = (item["kind"], item["name"])
        if key not in used_keys:
            result_items.append(item)
            used_keys.add(key)

    if len(result_items) < limit:
        for _, item in scored_cards[card_quota:] + scored_non_cards:
            key = (item["kind"], item["name"])
            if key not in used_keys:
                result_items.append(item)
                used_keys.add(key)
            if len(result_items) >= limit:
                break

    return result_items[:limit]


def resolve_graph_entity(
    query: str,
    local_data: dict[str, Any],
    kind: str = "auto",
) -> dict[str, Any] | None:
    """Menentukan entitas pusat terbaik (Card, Archetype, GameConcept, atau PSCTRule) dari kueri bebas."""
    idx = _ensure_search_index(local_data)
    q_raw = (query or "").strip()
    if not q_raw:
        return None

    kind_norm = (kind or "auto").lower().strip()
    q_low = q_raw.lower()
    q_norm = normalize_search_text(q_raw)
    q_compact = compact_search_text(q_raw)
    q_tokens = q_norm.split() if q_norm else []

    best_card: tuple[float, dict[str, Any]] | None = None
    if kind_norm in ("auto", "card"):
        for entry in idx["cards"]:
            sc = _score_text_match(
                q_low, q_norm, q_compact, q_tokens,
                entry["name_low"], entry["norm"], entry["compact"], entry["tokens"],
            )
            if sc == 0.0 and q_norm and entry["arch_norm"] and q_norm in entry["arch_norm"]:
                sc = 560.0
            if sc > 0:
                total_sc = sc + min(25.0, entry["views"] / 500_000.0)
                if best_card is None or total_sc > best_card[0]:
                    best_card = (total_sc, entry["card"])

    best_arch: tuple[float, dict[str, Any]] | None = None
    if kind_norm in ("auto", "archetype"):
        for arch in idx["archetypes"]:
            sc = _score_text_match(
                q_low, q_norm, q_compact, q_tokens,
                arch["name_low"], arch["norm"], arch["compact"], arch["tokens"],
            )
            if sc > 0:
                total_sc = sc + min(18.0, arch["views"] / 1_000_000.0)
                if best_arch is None or total_sc > best_arch[0]:
                    best_arch = (total_sc, arch)

    best_concept: tuple[float, dict[str, Any]] | None = None
    if kind_norm in ("auto", "concept", "gameconcept"):
        for conc in idx["concepts"]:
            sc = _score_text_match(
                q_low, q_norm, q_compact, q_tokens,
                conc["name_low"], conc["norm"], conc["compact"], conc["tokens"],
            )
            if sc > 0 and (best_concept is None or sc > best_concept[0]):
                best_concept = (sc, conc)

    best_psct: tuple[float, dict[str, Any]] | None = None
    if kind_norm in ("auto", "psct", "psctrule"):
        for p in idx["psct"]:
            if p["id"].lower() == q_low:
                best_psct = (1000.0, p)
                break
            sc = _score_text_match(
                q_low, q_norm, q_compact, q_tokens,
                p["name_low"], p["norm"], p["compact"], p["tokens"],
            )
            if sc > 0 and (best_psct is None or sc > best_psct[0]):
                best_psct = (sc, p)

    if kind_norm == "card" and best_card:
        return {"kind": "card", "name": best_card[1]["name"], "card": best_card[1]}
    if kind_norm == "archetype" and best_arch:
        return {"kind": "archetype", "name": best_arch[1]["name"]}
    if kind_norm in ("concept", "gameconcept") and best_concept:
        return {"kind": "concept", "name": best_concept[1]["name"]}
    if kind_norm in ("psct", "psctrule") and best_psct:
        return {"kind": "psct", "name": best_psct[1]["name"], "id": best_psct[1]["id"]}

    # Mode otomatis:
    # 1. Jika GameConcept atau PSCTRule cocok persis & tidak ada Kartu yang cocok persis (misal: "Synchro Summon")
    if best_concept and best_concept[0] >= 950.0 and (not best_card or best_card[0] < 950.0):
        return {"kind": "concept", "name": best_concept[1]["name"]}
    if best_psct and best_psct[0] >= 950.0 and (not best_card or best_card[0] < 950.0):
        return {"kind": "psct", "name": best_psct[1]["name"], "id": best_psct[1]["id"]}

    # 2. Utamakan Kartu bila ada kartu dengan skor tinggi (termasuk pencarian parsial kartu seperti "blue eyes", "maxx c")
    if best_card and (
        not best_concept or best_card[0] >= best_concept[0] - 30.0
    ) and (
        not best_psct or best_card[0] >= best_psct[0] - 30.0
    ):
        # Jika pengguna mengetik nama persis Archetype murni yang tidak punya kartu bernama persis sama (misal: "Tearlaments")
        if (
            best_arch
            and best_arch[0] >= 960.0
            and best_card[0] < 950.0
            and best_arch[1]["name_low"] == q_low
        ):
            return {"kind": "archetype", "name": best_arch[1]["name"]}
        return {"kind": "card", "name": best_card[1]["name"], "card": best_card[1]}

    if best_arch:
        return {"kind": "archetype", "name": best_arch[1]["name"]}
    if best_concept:
        return {"kind": "concept", "name": best_concept[1]["name"]}
    if best_psct:
        return {"kind": "psct", "name": best_psct[1]["name"], "id": best_psct[1]["id"]}

    # 3. Fallback typo fuzzy (difflib) untuk nama kartu atau deskripsi kartu
    if len(q_norm) >= 3:
        fuzzy_best: tuple[float, dict[str, Any]] | None = None
        for entry in idx["cards"]:
            if not entry["norm"]:
                continue
            if entry["norm"][0] != q_norm[0] and q_norm[:3] not in entry["norm"]:
                continue
            ratio = difflib.SequenceMatcher(None, q_norm, entry["norm"]).ratio()
            if ratio >= 0.66:
                sc = ratio * 500.0 + min(15.0, entry["views"] / 1_000_000.0)
                if fuzzy_best is None or sc > fuzzy_best[0]:
                    fuzzy_best = (sc, entry["card"])
        if fuzzy_best:
            return {"kind": "card", "name": fuzzy_best[1]["name"], "card": fuzzy_best[1]}

        for entry in idx["cards"]:
            c = entry["card"]
            if q_low in (c.get("desc") or "").lower():
                return {"kind": "card", "name": c["name"], "card": c}

    return None


def build_local_subgraph(
    entity_query: str,
    local_data: dict[str, Any],
    max_edges: int = 50,
    hop_depth: int = 1,
    kind: str = "auto",
) -> dict[str, Any]:
    """Membangun struktur sub-graf (nodes, links, categories) dari JSON lokal untuk Card/Archetype/Concept/PSCT."""
    cards = local_data.get("cards") or []
    psct_list = local_data.get("psct") or []
    psct_map = {p["id"]: p for p in psct_list}
    rulings = local_data.get("rulings") or []
    faqs = local_data.get("faqs") or []
    rulebook = local_data.get("rulebook") or []

    cat_idx = {name: i for i, name in enumerate(CATEGORY_ORDER)}
    categories = [{"name": c} for c in CATEGORY_ORDER]

    resolved = resolve_graph_entity(entity_query, local_data, kind=kind)
    if not resolved:
        return {"nodes": [], "links": [], "categories": categories}

    nodes: dict[str, dict[str, Any]] = {}
    links: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()

    def _add_node(nid: str, name: str, cat: str, size: int = 20) -> None:
        if nid not in nodes:
            short = name if len(name) <= 40 else name[:37] + "..."
            nodes[nid] = {
                "id": nid,
                "name": short,
                "value": f"[{cat}] {name}",
                "category": cat_idx.get(cat, 0),
                "symbolSize": size,
            }

    def _add_edge(src: str, dst: str, label: str) -> None:
        if len(links) >= max_edges or src == dst:
            return
        key = (src, dst, label)
        if key not in seen_edges:
            seen_edges.add(key)
            links.append({"source": src, "target": dst, "value": label})

    r_kind = resolved["kind"]

    if r_kind == "card":
        center = resolved["card"]
        cid = f"card_{center['id']}"
        _add_node(cid, center["name"], "Card", size=36)

        if center.get("archetype"):
            aid = f"arch_{center['archetype']}"
            _add_node(aid, center["archetype"], "Archetype", size=26)
            _add_edge(cid, aid, "BELONGS_TO_ARCHETYPE")

        if center.get("type"):
            tid = f"ctype_{center['type']}"
            _add_node(tid, center["type"], "CardType", size=20)
            _add_edge(cid, tid, "IS_CARD_TYPE")

        if center.get("attribute"):
            atid = f"attr_{center['attribute']}"
            _add_node(atid, center["attribute"], "Attribute", size=20)
            _add_edge(cid, atid, "HAS_ATTRIBUTE")

        if center.get("race"):
            rcid = f"race_{center['race']}"
            _add_node(rcid, center["race"], "MonsterRace", size=20)
            _add_edge(cid, rcid, "HAS_RACE")

        for fmt, field_name in (("TCG", "ban_tcg"), ("OCG", "ban_ocg"), ("Goat", "ban_goat")):
            st_val = center.get(field_name, "Unlimited")
            if st_val and st_val != "Unlimited":
                fid = f"fmt_{fmt}"
                _add_node(fid, fmt, "Format", size=23)
                _add_edge(cid, fid, f"BANNED_IN ({st_val})")

        psct_info = center.get("psct") or {}
        for prid in psct_info.get("psct_rule_ids", [])[:8]:
            p_obj = psct_map.get(prid)
            pname = p_obj["name"] if p_obj else prid
            nid = f"psct_{prid}"
            _add_node(nid, pname, "PSCTRule", size=20)
            _add_edge(cid, nid, "HAS_PSCT_PATTERN")

        for concept in psct_info.get("concepts", [])[:8]:
            gid = f"gc_{concept}"
            _add_node(gid, concept, "GameConcept", size=20)
            _add_edge(cid, gid, "USES_MECHANIC")

        cards_by_name = local_data.get("cards_by_name_lower") or {}
        for mcard in psct_info.get("mentioned_cards", [])[:8]:
            target_c = cards_by_name.get(mcard.lower())
            mid = f"card_{target_c['id']}" if target_c else f"mcard_{mcard}"
            _add_node(mid, mcard, "Card", size=23)
            _add_edge(cid, mid, "MENTIONS_CARD")

        for march in psct_info.get("mentioned_archetypes", [])[:5]:
            if march != center.get("archetype"):
                maid = f"arch_{march}"
                _add_node(maid, march, "Archetype", size=22)
                _add_edge(cid, maid, "MENTIONS_ARCHETYPE")

        # Kartu lain yang me-mention kartu ini secara eksplisit
        center_name_low = center["name"].lower()
        mentioning_peers = [
            c
            for c in cards
            if c["id"] != center["id"]
            and any(mc.lower() == center_name_low for mc in ((c.get("psct") or {}).get("mentioned_cards") or []))
        ][:5]
        for mp in mentioning_peers:
            mpid = f"card_{mp['id']}"
            _add_node(mpid, mp["name"], "Card", size=22)
            _add_edge(mpid, cid, "MENTIONS_CARD")

        if center.get("konami_id"):
            kid = int(center["konami_id"])
            rel_faqs = [f for f in faqs if f.get("konami_id") == kid][:2]
            for fq in rel_faqs:
                fqid = f"faq_{fq['id']}"
                _add_node(fqid, f"FAQ: {center['name']}", "CardFAQ", size=19)
                _add_edge(cid, fqid, "HAS_FAQ")

            rel_rulings = [r for r in rulings if kid in (r.get("konami_ids") or [])][:5]
            for ru in rel_rulings:
                rid = f"ru_{ru['id']}"
                title = ru.get("title") or ru.get("question", "")[:45]
                _add_node(rid, f"{ru['id']}: {title}", "Ruling", size=19)
                _add_edge(rid, cid, "RULES_ON")

        # Ekspansi 2-Hop (atau peer archetype untuk konteks yang kaya)
        peer_limit = 10 if hop_depth >= 2 else 4
        if center.get("archetype"):
            aid = f"arch_{center['archetype']}"
            peers = [
                p for p in cards if p.get("archetype") == center["archetype"] and p["id"] != center["id"]
            ][:peer_limit]
            for peer in peers:
                pid = f"card_{peer['id']}"
                _add_node(pid, peer["name"], "Card", size=22)
                _add_edge(pid, aid, "BELONGS_TO_ARCHETYPE")

        if hop_depth >= 2:
            for concept in psct_info.get("concepts", [])[:4]:
                gid = f"gc_{concept}"
                matching_rb = [
                    rb for rb in rulebook if concept in (rb.get("concepts") or [])
                ][:2]
                for rb in matching_rb:
                    rbid = f"rb_{rb['id']}"
                    _add_node(rbid, rb.get("section_title", rb["id"]), "RuleChunk", size=18)
                    _add_edge(rbid, gid, "EXPLAINS_CONCEPT")

    elif r_kind == "archetype":
        arch_name = resolved["name"]
        aid = f"arch_{arch_name}"
        _add_node(aid, arch_name, "Archetype", size=36)

        members = [c for c in cards if c.get("archetype") == arch_name][: min(max_edges, 22)]
        for m in members:
            mid = f"card_{m['id']}"
            _add_node(mid, m["name"], "Card", size=24)
            _add_edge(mid, aid, "BELONGS_TO_ARCHETYPE")
            if hop_depth >= 2:
                for fmt, fn in (("TCG", "ban_tcg"), ("OCG", "ban_ocg")):
                    st_val = m.get(fn, "Unlimited")
                    if st_val and st_val != "Unlimited":
                        fid = f"fmt_{fmt}"
                        _add_node(fid, fmt, "Format", size=21)
                        _add_edge(mid, fid, f"BANNED_IN ({st_val})")
                for concept in ((m.get("psct") or {}).get("concepts") or [])[:2]:
                    gid = f"gc_{concept}"
                    _add_node(gid, concept, "GameConcept", size=19)
                    _add_edge(mid, gid, "USES_MECHANIC")

    elif r_kind == "concept":
        cname = resolved["name"]
        gid = f"gc_{cname}"
        _add_node(gid, cname, "GameConcept", size=36)

        for rb in [r for r in rulebook if cname in (r.get("concepts") or [])][:8]:
            rbid = f"rb_{rb['id']}"
            _add_node(rbid, rb.get("section_title", rb["id"]), "RuleChunk", size=22)
            _add_edge(rbid, gid, "EXPLAINS_CONCEPT")

        rel_cards = [
            c for c in cards if cname in ((c.get("psct") or {}).get("concepts") or [])
        ][: min(max_edges, 18)]
        for c in rel_cards:
            cid = f"card_{c['id']}"
            _add_node(cid, c["name"], "Card", size=23)
            _add_edge(cid, gid, "USES_MECHANIC")
            if hop_depth >= 2 and c.get("archetype"):
                aid = f"arch_{c['archetype']}"
                _add_node(aid, c["archetype"], "Archetype", size=19)
                _add_edge(cid, aid, "BELONGS_TO_ARCHETYPE")

    elif r_kind == "psct":
        pname = resolved["name"]
        pid_val = resolved["id"]
        pnid = f"psct_{pid_val}"
        _add_node(pnid, pname, "PSCTRule", size=36)

        rel_cards = [
            c for c in cards if pid_val in ((c.get("psct") or {}).get("psct_rule_ids") or [])
        ][: min(max_edges, 20)]
        for c in rel_cards:
            cid = f"card_{c['id']}"
            _add_node(cid, c["name"], "Card", size=23)
            _add_edge(cid, pnid, "HAS_PSCT_PATTERN")
            if hop_depth >= 2 and c.get("archetype"):
                aid = f"arch_{c['archetype']}"
                _add_node(aid, c["archetype"], "Archetype", size=19)
                _add_edge(cid, aid, "BELONGS_TO_ARCHETYPE")

    # Buang node yatim yang tidak terhubung jika batas max_edges tercapai (kecuali node pusat)
    center_id = next(iter(nodes.keys()))
    connected_ids = {center_id}
    for l in links:
        connected_ids.add(l["source"])
        connected_ids.add(l["target"])
    filtered_nodes = [n for nid, n in nodes.items() if nid in connected_ids]

    return {
        "nodes": filtered_nodes,
        "links": links[:max_edges],
        "categories": categories,
    }
