"""Klien koneksi Neo4j, pemeriksaan status, statistik Knowledge Graph, dan ekstraksi Subgraph ECharts."""

from __future__ import annotations

import socket
from typing import Any
from urllib.parse import urlparse

from loguru import logger
from neo4j import Driver, GraphDatabase

from src.config import Settings, get_settings


class Neo4jGraphClient:
    """Wrapper resmi Neo4j Python Driver untuk kueri Cypher & visualisasi Knowledge Graph."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._driver: Driver | None = None

    @property
    def driver(self) -> Driver:
        if self._driver is None:
            self._driver = GraphDatabase.driver(
                self.settings.neo4j_uri,
                auth=(self.settings.neo4j_username, self.settings.neo4j_password),
                connection_timeout=6.0,
            )
        return self._driver

    def close(self) -> None:
        if self._driver is not None:
            self._driver.close()
            self._driver = None

    def check_connection(self) -> tuple[bool, str]:
        """Memeriksa apakah database Neo4j aktif dan dapat diakses dengan pre-check cepat."""
        try:
            parsed = urlparse(self.settings.neo4j_uri)
            host = parsed.hostname or "localhost"
            port = parsed.port or 7687
            with socket.create_connection((host, port), timeout=0.6):
                pass
        except OSError as sock_err:
            return False, f"Port Neo4j {host}:{port} belum aktif ({sock_err})"

        try:
            self.driver.verify_connectivity()
            records = self.run_query("RETURN 'connected' AS status")
            if records:
                return True, f"Terhubung ke Neo4j ({self.settings.neo4j_uri})"
            return False, "Tidak mendapat respons dari Neo4j."
        except Exception as exc:
            return False, str(exc)

    def run_query(
        self,
        cypher: str,
        parameters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Menjalankan kueri Cypher baca/tulis dan mengembalikan list dictionary."""
        with self.driver.session(database=self.settings.neo4j_database) as session:
            result = session.run(cypher, parameters or {})
            return [record.data() for record in result]

    def run_batch_write(
        self,
        cypher: str,
        rows: list[dict[str, Any]],
        batch_size: int = 800,
    ) -> int:
        """Menjalankan UNWIND $batch dalam potongan batch agar hemat memori untuk 14.000+ kartu."""
        if not rows:
            return 0
        total = 0
        with self.driver.session(database=self.settings.neo4j_database) as session:
            for i in range(0, len(rows), batch_size):
                chunk = rows[i : i + batch_size]
                session.execute_write(lambda tx, b=chunk: tx.run(cypher, batch=b).consume())
                total += len(chunk)
        return total

    def get_graph_statistics(self) -> dict[str, int]:
        """Mengambil jumlah masing-masing tipe Node dan Relasi di Neo4j."""
        node_labels = [
            "Card",
            "Archetype",
            "RuleChunk",
            "RuleSection",
            "PSCTRule",
            "Ruling",
            "CardFAQ",
            "Format",
            "BanStatus",
            "GameConcept",
        ]
        stats: dict[str, int] = {}
        for label in node_labels:
            res = self.run_query(f"MATCH (n:`{label}`) RETURN count(n) AS cnt")
            stats[label] = int(res[0]["cnt"]) if res else 0

        rel_res = self.run_query("MATCH ()-[r]->() RETURN count(r) AS cnt")
        stats["Relationships"] = int(rel_res[0]["cnt"]) if rel_res else 0

        emb_res = self.run_query(
            "MATCH (n) WHERE n.embedding IS NOT NULL RETURN count(n) AS cnt"
        )
        stats["EmbeddedNodes"] = int(emb_res[0]["cnt"]) if emb_res else 0
        return stats

    def _find_center_node(
        self,
        entity_query: str,
        target_kind: str = "auto",
    ) -> dict[str, Any] | None:
        """Mencari node pusat secara cepat menggunakan indeks unik terlebih dahulu sebelum CONTAINS."""
        q = (entity_query or "").strip()
        if not q:
            return None
        kind = (target_kind or "auto").lower().strip()

        if kind == "card":
            exact = self.run_query(
                "MATCH (c:Card {name: $q}) RETURN elementId(c) AS cid, 'Card' AS clabel, c.name AS cname LIMIT 1",
                {"q": q},
            )
            if exact:
                return exact[0]
            sub = self.run_query(
                """
                MATCH (c:Card)
                WHERE toLower(c.name) CONTAINS toLower($q)
                RETURN elementId(c) AS cid, 'Card' AS clabel, c.name AS cname
                ORDER BY CASE WHEN toLower(c.name) = toLower($q) THEN 0 ELSE 1 END,
                         coalesce(c.views, 0) DESC
                LIMIT 1
                """,
                {"q": q},
            )
            return sub[0] if sub else None

        if kind == "archetype":
            exact = self.run_query(
                "MATCH (a:Archetype {name: $q}) RETURN elementId(a) AS cid, 'Archetype' AS clabel, a.name AS cname LIMIT 1",
                {"q": q},
            )
            if exact:
                return exact[0]
            sub = self.run_query(
                """
                MATCH (a:Archetype)
                WHERE toLower(a.name) CONTAINS toLower($q)
                RETURN elementId(a) AS cid, 'Archetype' AS clabel, a.name AS cname
                ORDER BY CASE WHEN toLower(a.name) = toLower($q) THEN 0 ELSE 1 END
                LIMIT 1
                """,
                {"q": q},
            )
            return sub[0] if sub else None

        if kind in ("concept", "gameconcept"):
            exact = self.run_query(
                "MATCH (g:GameConcept {name: $q}) RETURN elementId(g) AS cid, 'GameConcept' AS clabel, g.name AS cname LIMIT 1",
                {"q": q},
            )
            if exact:
                return exact[0]
            sub = self.run_query(
                """
                MATCH (g:GameConcept)
                WHERE toLower(g.name) CONTAINS toLower($q)
                RETURN elementId(g) AS cid, 'GameConcept' AS clabel, g.name AS cname
                ORDER BY CASE WHEN toLower(g.name) = toLower($q) THEN 0 ELSE 1 END
                LIMIT 1
                """,
                {"q": q},
            )
            return sub[0] if sub else None

        if kind in ("psct", "psctrule"):
            sub = self.run_query(
                """
                MATCH (p:PSCTRule)
                WHERE p.id = $q OR p.name = $q
                   OR toLower(p.name) CONTAINS toLower($q)
                RETURN elementId(p) AS cid, 'PSCTRule' AS clabel, p.name AS cname
                ORDER BY CASE WHEN toLower(p.name) = toLower($q) OR toLower(p.id) = toLower($q) THEN 0 ELSE 1 END
                LIMIT 1
                """,
                {"q": q},
            )
            return sub[0] if sub else None

        # Mode otomatis: cek indeks unik Card -> Archetype -> GameConcept lebih dulu
        for cypher_exact in (
            "MATCH (n:Card {name: $q}) RETURN elementId(n) AS cid, 'Card' AS clabel, n.name AS cname LIMIT 1",
            "MATCH (n:Archetype {name: $q}) RETURN elementId(n) AS cid, 'Archetype' AS clabel, n.name AS cname LIMIT 1",
            "MATCH (n:GameConcept {name: $q}) RETURN elementId(n) AS cid, 'GameConcept' AS clabel, n.name AS cname LIMIT 1",
        ):
            res = self.run_query(cypher_exact, {"q": q})
            if res:
                return res[0]

        fallback = self.run_query(
            """
            MATCH (center)
            WHERE (center:Card AND toLower(center.name) CONTAINS toLower($q))
               OR (center:Archetype AND toLower(center.name) CONTAINS toLower($q))
               OR (center:GameConcept AND toLower(center.name) CONTAINS toLower($q))
               OR (center:PSCTRule AND toLower(center.name) CONTAINS toLower($q))
            RETURN elementId(center) AS cid,
                   labels(center)[0] AS clabel,
                   coalesce(center.name, center.id) AS cname
            ORDER BY CASE WHEN toLower(coalesce(center.name, '')) = toLower($q) THEN 0 ELSE 1 END,
                     CASE WHEN center:Card THEN 0 ELSE 1 END,
                     coalesce(center.views, 0) DESC
            LIMIT 1
            """,
            {"q": q},
        )
        return fallback[0] if fallback else None

    def get_subgraph_for_echarts(
        self,
        entity_query: str = "Ash Blossom & Joyous Spring",
        hop_depth: int = 1,
        max_edges: int = 60,
        target_kind: str = "auto",
    ) -> dict[str, Any]:
        """Mengambil subgraph di sekitar kartu/archetype/konsep dengan node pusat dijamin di urutan pertama."""
        category_order = [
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
        cat_index = {name: idx for idx, name in enumerate(category_order)}

        center = self._find_center_node(entity_query, target_kind=target_kind)
        if not center:
            return {
                "nodes": [],
                "links": [],
                "categories": [{"name": c} for c in category_order],
            }

        cid = str(center["cid"])
        clabel = str(center["clabel"] or "Card")
        cname = str(center["cname"] or entity_query)
        if clabel not in cat_index:
            cat_index[clabel] = len(category_order)
            category_order.append(clabel)

        nodes_map: dict[str, dict[str, Any]] = {
            cid: {
                "id": cid,
                "name": cname if len(cname) <= 42 else cname[:39] + "...",
                "value": f"[{clabel}] {cname}",
                "category": cat_index[clabel],
                "symbolSize": 36,
            }
        }
        links: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str, str]] = set()

        hop1_limit = int(max_edges) if hop_depth <= 1 else max(18, int(max_edges * 0.6))
        cypher_1hop = """
        MATCH (center)-[r]-(neighbor)
        WHERE elementId(center) = $cid
        WITH center, r, neighbor
        ORDER BY coalesce(neighbor.views, 0) DESC
        LIMIT $limit_edges
        RETURN
            elementId(center) AS src_id,
            labels(center)[0] AS src_label,
            coalesce(center.name, center.title, center.status, center.id) AS src_name,
            type(r) AS rel_type,
            coalesce(r.status, r.format, '') AS rel_prop,
            startNode(r) = center AS is_outgoing,
            elementId(neighbor) AS dst_id,
            labels(neighbor)[0] AS dst_label,
            coalesce(neighbor.name, neighbor.title, neighbor.question, neighbor.section_title, neighbor.status, neighbor.id) AS dst_name
        """
        rows = list(
            self.run_query(cypher_1hop, {"cid": cid, "limit_edges": hop1_limit})
        )

        if hop_depth >= 2 and len(rows) < int(max_edges):
            rem_edges = max(10, int(max_edges) - len(rows))
            # Ekspansi hop ke-2 hanya melalui jembatan semantik (hindari super-hub generik seperti Effect Monster / DARK)
            cypher_2hop = """
            MATCH (center)-[r1]-(mid)-[r2]-(n2)
            WHERE elementId(center) = $cid
              AND n2 <> center
              AND (mid:Archetype OR mid:Card OR mid:Ruling OR mid:GameConcept OR mid:PSCTRule)
              AND NOT (n2:CardType OR n2:Attribute OR n2:MonsterRace OR n2:BanStatus)
            WITH r1, mid, r2, n2
            ORDER BY coalesce(n2.views, 0) DESC
            LIMIT $rem_edges
            UNWIND [
                {
                    s: startNode(r1),
                    r: r1,
                    e: endNode(r1)
                },
                {
                    s: startNode(r2),
                    r: r2,
                    e: endNode(r2)
                }
            ] AS step
            WITH DISTINCT step.r AS r, step.s AS s, step.e AS e
            RETURN
                elementId(s) AS src_id,
                labels(s)[0] AS src_label,
                coalesce(s.name, s.title, s.question, s.section_title, s.status, s.id) AS src_name,
                type(r) AS rel_type,
                coalesce(r.status, r.format, '') AS rel_prop,
                true AS is_outgoing,
                elementId(e) AS dst_id,
                labels(e)[0] AS dst_label,
                coalesce(e.name, e.title, e.question, e.section_title, e.status, e.id) AS dst_name
            """
            rows.extend(
                self.run_query(cypher_2hop, {"cid": cid, "rem_edges": rem_edges})
            )

        for row in rows:
            if len(links) >= int(max_edges):
                break
            for prefix in ("src", "dst"):
                nid = str(row[f"{prefix}_id"])
                nlabel = str(row[f"{prefix}_label"] or "Node")
                raw_name = str(row[f"{prefix}_name"] or nid)
                short_name = raw_name if len(raw_name) <= 42 else raw_name[:39] + "..."
                if nlabel not in cat_index:
                    cat_index[nlabel] = len(category_order)
                    category_order.append(nlabel)
                if nid not in nodes_map:
                    size = 24 if nlabel == "Card" else 19
                    nodes_map[nid] = {
                        "id": nid,
                        "name": short_name,
                        "value": f"[{nlabel}] {raw_name}",
                        "category": cat_index[nlabel],
                        "symbolSize": size,
                    }

            s_id = str(row["src_id"]) if row["is_outgoing"] else str(row["dst_id"])
            t_id = str(row["dst_id"]) if row["is_outgoing"] else str(row["src_id"])
            rel_label = str(row["rel_type"])
            if row.get("rel_prop"):
                rel_label = f"{rel_label} ({row['rel_prop']})"

            edge_key = (s_id, t_id, rel_label)
            if edge_key not in seen_edges:
                seen_edges.add(edge_key)
                links.append(
                    {
                        "source": s_id,
                        "target": t_id,
                        "value": rel_label,
                    }
                )

        categories = [{"name": c} for c in category_order]
        return {
            "nodes": list(nodes_map.values()),
            "links": links,
            "categories": categories,
        }
