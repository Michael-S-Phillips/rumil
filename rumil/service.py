"""One object that wires the library, registries, verification, and formatting together.

The MCP server (for Claude), the web app (library window), and the CLI all use this.
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import threading
from pathlib import Path
from typing import Any, Iterable

from .config import Config
from .csl import clean_item, summary, today_date, year_of
from .db import Library, NotFound
from .exporters import to_csljson, to_ris
from .ids import normalize_doi
from .bibtex import to_bibtex
from .formatting import Formatter, StyleRegistry
from .http import Http, HttpError
from .jobs import JobManager
from .resolvers import Resolver, pdf_text
from .textutil import fold, name_key, strip_markup, title_in_text
from .verify import Verifier, describe_status


class Rumil:
    def __init__(self, cfg: Config | None = None, http: Http | None = None):
        self.cfg = cfg or Config()
        self.cfg.home.mkdir(parents=True, exist_ok=True)
        self.http = http or Http(self.cfg.get("contact_email", ""))
        self.lib = Library(self.cfg)
        self.resolver = Resolver(self.http, self.cfg.get("ads_token", ""))
        self.verifier = Verifier(self.lib, self.resolver)
        self.styles = StyleRegistry(self.cfg, self.http)
        self.formatter = Formatter(self.lib, self.styles)
        self.jobs = JobManager()
        self._export_timer: threading.Timer | None = None
        self._export_lock = threading.Lock()
        try:
            self.lib.backup_if_due()
        except Exception:
            pass

    # ------------------------------------------------------------ housekeeping
    def changed(self, delay: float = 1.5) -> None:
        """Schedule a (debounced) rewrite of library.bib / library.json."""
        with self._export_lock:
            if self._export_timer:
                self._export_timer.cancel()
            self._export_timer = threading.Timer(delay, self._export_now)
            self._export_timer.daemon = True
            self._export_timer.start()

    def _export_now(self) -> None:
        try:
            self.lib.auto_export()
        except Exception:
            pass
        try:
            self.lib.backup_if_due()  # long-running servers still get one snapshot per day
        except Exception:
            pass

    def flush(self) -> None:
        with self._export_lock:
            if self._export_timer:
                self._export_timer.cancel()
                self._export_timer = None
        self._export_now()

    # -------------------------------------------------------------- adding
    def add(self, identifier: str, *, collection: str | None = None, tags: Iterable[str] = (), citekey: str | None = None,
            download_pdf: bool = True, actor: str = "user") -> dict:
        """Add a reference by DOI, arXiv id, ISBN, PMID, ADS bibcode, or URL. Metadata comes from the registry."""
        identifier = (identifier or "").strip()
        if not identifier:
            raise ValueError("Give a DOI, arXiv id, ISBN, PMID, ADS bibcode, or URL")
        existing = self.lib.get(identifier.lstrip("@"), full=False)
        if existing and not re.search(r"[/.:]", identifier):
            return {"status": "exists", "item": self._item_out(existing), "message": f"Already in library as @{existing['citekey']}"}
        reg = self.resolver.resolve(identifier)
        dups = self.lib.find_duplicates_of(reg.csl, strong_only=True)
        if dups:
            d = dups[0][0]
            if collection:
                self.lib.add_to_collection(collection, [d["id"]])
            if tags:
                self.lib.add_tags([d["id"]], list(tags))
            self.changed()
            return {"status": "exists", "item": self._item_out(self.lib.get(d["id"])),
                    "message": f"Already in library as @{d['citekey']} ({dups[0][1]})", "warnings": reg.warnings}
        csl = dict(reg.csl)
        given = normalize_doi(identifier)
        if given and csl.get("DOI") and given.lower() == csl["DOI"].lower():
            csl["DOI"] = given  # keep the publisher's capitals ('...<0987:HSESAT>2.0.CO;2'); Crossref lowercases some
        if not reg.authoritative and not csl.get("accessed"):
            csl["accessed"] = today_date()
        item = self.lib.add_item(csl, source=reg.source, citekey=citekey, collections=[collection] if collection else [],
                                 tags=tags, actor=actor)
        vr = self.verifier.verify_with(item, reg)
        self.lib.set_verification(item["id"], vr.status, vr.details(), vr.suggestions)
        if reg.registry_record.get("bibcode"):
            self.lib.update_item(item["id"], patch={"note": f"ADS bibcode: {reg.registry_record['bibcode']}"}, actor=actor,
                                 reset_verification=False)
        pdf = None
        if download_pdf and reg.pdf_url:
            pdf = self.attach_pdf_from_url(item["id"], reg.pdf_url)
        self.changed()
        out = {"status": "added", "item": self._item_out(self.lib.get(item["id"])), "source": reg.source,
               "warnings": reg.warnings + self._possible_dup_warnings(item)}
        if pdf:
            out["pdf"] = pdf
        return out

    def add_manual(self, csl: dict, *, evidence_url: str | None = None, collection: str | None = None,
                   tags: Iterable[str] = (), citekey: str | None = None, actor: str = "user") -> dict:
        """Add a work that has no identifier (e.g. an LPSC abstract), checked against an evidence URL."""
        csl = clean_item(csl)
        if not csl.get("title"):
            raise ValueError("A manual reference needs at least a title")
        dups = self.lib.find_duplicates_of(csl, strong_only=True)
        if dups:
            d = dups[0][0]
            return {"status": "exists", "item": self._item_out(self.lib.get(d["id"])),
                    "message": f"Already in library as @{d['citekey']} ({dups[0][1]})"}
        status, summary_txt, checks = "unverified", "Entered by hand; no registry record", []
        if evidence_url:
            csl.setdefault("URL", evidence_url)
            try:
                resp = self.http.request(evidence_url, retries=1)
                if resp.ok:
                    body = resp.body
                    text = pdf_text(body, max_pages=3) if (body[:5] == b"%PDF-") else strip_markup(resp.text)
                    t_ok = title_in_text(csl.get("title", ""), text)
                    fam = ((csl.get("author") or [{}])[0].get("family") or "")
                    a_ok = (not fam) or fold(fam) in fold(text)
                    yr = year_of(csl)
                    y_ok = (not yr) or str(yr) in text
                    checks.append({"check": "title_at_evidence_url", "ok": t_ok})
                    checks.append({"check": "first_author_at_evidence_url", "ok": a_ok})
                    checks.append({"check": "year_at_evidence_url", "ok": y_ok})
                    if t_ok and a_ok and y_ok:
                        status, summary_txt = "verified_no_doi", f"Title, first author, and year found at {evidence_url}"
                    else:
                        missing = [n for n, ok in (("the title", t_ok), ("the first author", a_ok), ("the year", y_ok)) if not ok]
                        summary_txt = f"Evidence page does not show {', '.join(missing)}; check the details"
                else:
                    summary_txt = f"Evidence URL returned HTTP {resp.status}"
            except HttpError as e:
                summary_txt = f"Could not fetch evidence URL: {e}"
        item = self.lib.add_item(csl, source="manual", citekey=citekey, collections=[collection] if collection else [],
                                 tags=tags, actor=actor)
        self.lib.set_verification(item["id"], status, {"summary": summary_txt, "checks": checks, "issues": []}, [])
        if status != "verified_no_doi" and csl.get("type") in ("article-journal", "paper-conference", "chapter", "book"):
            # Give the registry a chance (it may have a DOI after all).
            try:
                self.verifier.verify_and_store(item["id"])
            except Exception:
                pass
        self.changed()
        return {"status": "added", "item": self._item_out(self.lib.get(item["id"])),
                "warnings": self._possible_dup_warnings(item)}

    def _possible_dup_warnings(self, item: dict) -> list[str]:
        return [f"Possible duplicate of @{d['citekey']} ({why}); review it in the Duplicates view"
                for d, why, _ in self.lib.find_duplicates_of(item["csl"], exclude_id=item["id"])][:3]

    def attach_pdf_from_url(self, ref: Any, url: str) -> dict | None:
        item = self.lib.require(ref, full=False)
        try:
            resp = self.http.request(url, accept="application/pdf", retries=1, timeout=40)
        except HttpError as e:
            return {"saved": False, "reason": str(e)}
        if not resp.ok or resp.body[:5] != b"%PDF-":
            self.lib.add_attachment(item["id"], title="PDF (publisher link)", url=url, content_type="application/pdf",
                                    link_mode="linked_url")
            return {"saved": False, "reason": "PDF needs a login or subscription; saved the link instead", "url": url}
        folder = self.cfg.storage_dir / item["citekey"]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{item['citekey']}.pdf"
        path.write_bytes(resp.body)
        self.lib.add_attachment(item["id"], title="Full Text PDF", path=str(path), url=url, content_type="application/pdf",
                                link_mode="imported_url")
        return {"saved": True, "path": str(path)}

    # ------------------------------------------------------- attaching local files
    def attach_file(self, ref: Any, path: str | Path, *, mode: str = "copy", title: str | None = None, force: bool = False,
                    dry_run: bool = False, actor: str = "user") -> dict:
        """Attach a PDF that is already on disk to a reference.

        mode="copy" copies it into storage/<citekey>/<citekey>.pdf (for files on drives that aren't always mounted);
        mode="link" records the path where it is. The file must really be a PDF, and must look like the right paper
        (its first pages show the reference's title, see check_pdf_matches) unless force=True. A refusal is returned
        as {"status": "refused", "reason": ...}, not raised, so batch callers can carry on."""
        item = self.lib.require(ref)
        out: dict[str, Any] = {"status": "refused", "citekey": item["citekey"], "attachment_id": None, "path": None,
                               "mode": mode, "warnings": []}

        def refuse(reason: str, **extra) -> dict:
            out.update(reason=reason, **extra)
            return out

        if mode not in ("copy", "link"):
            return refuse("mode must be 'copy' or 'link'")
        given = Path(str(path)).expanduser()
        try:
            src = given.resolve(strict=True)
        except (OSError, RuntimeError):
            return refuse(f"No file at {given}")
        if not src.is_file():
            return refuse(f"{given} is not a regular file")
        size = src.stat().st_size
        if size > MAX_ATTACH_BYTES:
            return refuse(f"{src.name} is {size / 2**20:.0f} MB; the limit is {MAX_ATTACH_BYTES // 2**20} MB")
        with src.open("rb") as fh:
            if fh.read(5) != b"%PDF-":
                return refuse(f"{src.name} is not a PDF (it does not start with %PDF-); only PDFs can be attached")
        sha = _sha256(src)
        for a in item["attachments"]:
            ap = Path(a["path"]) if a.get("path") else None
            if not ap:
                continue
            try:
                same = ap.resolve() == src or (ap.is_file() and ap.stat().st_size == size and _sha256(ap) == sha)
            except OSError:
                same = False
            if same:
                out.update(status="already_attached", attachment_id=a["id"], path=a["path"],
                           message=f"@{item['citekey']} already has this PDF (attachment {a['id']})")
                return out
        check = check_pdf_matches(item["csl"], _first_pages_text(src))
        out["check"] = {k: v for k, v in check.items() if k not in ("title", "first_author")}
        if check["status"] in ("no_text", "no_title"):
            out["warnings"].append(check["message"])
        elif not check["ok"]:
            if not force:
                return refuse(check["message"] + ". If it is the right file (a supplement or thesis, say), attach it with force.")
            out["warnings"].append("Attached although the right-paper check failed (forced): " + check["message"])
        if mode == "copy":
            dest = self._storage_path(item["citekey"], sha)
            link_mode = "imported_file"
        else:
            dest = given.absolute()
            link_mode = "linked_file"
        out["path"] = str(dest)
        if dry_run:
            out["status"] = "would_attach"
            return out
        copied = False
        if mode == "copy" and not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            shutil.copyfile(src, tmp)
            tmp.replace(dest)
            copied = True
        try:
            with self.lib.tx():
                aid = self.lib.add_attachment(item["id"], title=title or "Full Text PDF", path=str(dest),
                                              content_type="application/pdf", link_mode=link_mode)
                self.lib.log(item["id"], "attach-file", {"attachment_id": aid, "original_path": str(given.absolute()),
                                                         "stored_path": str(dest), "mode": mode, "sha256": sha,
                                                         "forced": bool(force and not check["ok"])}, actor)
        except BaseException:
            if copied:
                dest.unlink(missing_ok=True)
            raise
        self.changed()
        out.update(status="attached", attachment_id=aid)
        return out

    def _storage_path(self, citekey: str, sha: str) -> Path:
        """storage/<citekey>/<citekey>.pdf, or -2, -3, ... when a different file already has the name. A file with
        the same content (left behind by an earlier attachment) is reused."""
        folder = self.cfg.storage_dir / citekey
        n = 1
        while True:
            p = folder / (f"{citekey}.pdf" if n == 1 else f"{citekey}-{n}.pdf")
            if not p.exists() or (p.is_file() and _sha256(p) == sha):
                return p
            n += 1

    def match_file_stem(self, stem: str) -> tuple[int | None, str]:
        """The item a file named <citekey>.pdf belongs to: exact citekey or alias first, then ignoring case."""
        r = self.lib.q1("SELECT id FROM items WHERE citekey = ? AND deleted = 0", (stem,))
        if r:
            return r[0], "citekey"
        r = self.lib.q1("SELECT i.id FROM aliases a JOIN items i ON i.id = a.item_id WHERE a.alias = ? AND i.deleted = 0", (stem,))
        if r:
            return r[0], "alias"
        rows = {x[0] for x in self.lib.q(
            "SELECT id FROM items WHERE lower(citekey) = lower(?) AND deleted = 0 UNION "
            "SELECT i.id FROM aliases a JOIN items i ON i.id = a.item_id WHERE lower(a.alias) = lower(?) AND i.deleted = 0",
            (stem, stem))}
        if len(rows) == 1:
            return rows.pop(), "citekey or alias (ignoring case)"
        return None, ("several references match ignoring case" if rows else "")

    def attach_folder(self, folder: str | Path, *, mode: str = "copy", recursive: bool = False, force: bool = False,
                      dry_run: bool = False, actor: str = "user") -> dict:
        """Attach every <citekey>.pdf in a folder to its reference (exact citekey or alias, then ignoring case).
        Other files are skipped; PDFs whose name matches no reference are listed as unmatched."""
        root = Path(str(folder)).expanduser()
        if not root.is_dir():
            raise FileNotFoundError(f"No folder at {root}")
        files = sorted(p for p in (root.rglob("*") if recursive else root.iterdir())
                       if p.is_file() and not p.name.startswith("."))
        results, unmatched, skipped = [], [], 0
        for p in files:
            if p.suffix.lower() != ".pdf":
                skipped += 1
                continue
            iid, how = self.match_file_stem(p.stem)
            if iid is None:
                unmatched.append({"file": str(p), **({"reason": how} if how else {})})
                continue
            try:
                r = self.attach_file(iid, p, mode=mode, force=force, dry_run=dry_run, actor=actor)
            except Exception as e:  # keep going; report the file
                r = {"status": "error", "reason": f"{type(e).__name__}: {e}", "citekey": self.lib.get(iid, full=False)["citekey"]}
            results.append({"file": str(p), "matched_by": how, **r})
        counts: dict[str, int] = {}
        for r in results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        summary_txt = (f"{len(results)} PDFs matched a reference ("
                       + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in sorted(counts.items())) + f"); "
                       f"{len(unmatched)} unmatched; {skipped} other files skipped" + (" (dry run: nothing written)" if dry_run else ""))
        return {"folder": str(root), "dry_run": dry_run, "mode": mode, "results": results, "unmatched": unmatched,
                "skipped": skipped, "counts": counts, "summary": summary_txt}

    def remove_attachment(self, ref: Any, attachment_id: int, actor: str = "user") -> dict:
        """Remove an attachment Rumil added. Deletes the file only if it is Rumil's own copy (inside the storage
        folder); a linked file is never deleted. Attachments synced from Zotero are refused: remove them in Zotero."""
        item = self.lib.require(ref, full=False)
        a = self.lib.attachment(int(attachment_id))
        if not a or a["item_id"] != item["id"]:
            raise NotFound(f"@{item['citekey']} has no attachment {attachment_id}")
        if a.get("zotero_key"):
            return {"status": "refused", "citekey": item["citekey"], "attachment_id": a["id"],
                    "reason": "This attachment comes from Zotero; remove it in Zotero (a re-sync would bring it back)"}
        path = Path(a["path"]) if a.get("path") else None
        delete_file = False
        if path and a.get("link_mode") != "linked_file" and path.is_file():
            try:
                inside = path.resolve().is_relative_to(self.cfg.storage_dir.resolve())
            except OSError:
                inside = False
            shared = self.lib.q1("SELECT COUNT(*) FROM attachments WHERE path = ? AND id != ?", (a["path"], a["id"]))[0]
            delete_file = inside and not shared
        self.lib.delete_attachment(a["id"], actor=actor, detail={"file_deleted": delete_file})
        if delete_file:
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()  # only if now empty
            except OSError:
                pass
        self.changed()
        return {"status": "removed", "citekey": item["citekey"], "attachment_id": a["id"], "path": a.get("path"),
                "file_deleted": delete_file}

    # ------------------------------------------------------------- finding
    def find(self, query: str = "", *, title: str = "", author: str = "", year: int | None = None, limit: int = 5,
             registries: bool = True) -> dict:
        """Search the library first, then the registries, for a work to cite."""
        q = " ".join(x for x in [query, title, author, str(year or "")] if x).strip()
        lib_hits, _ = self.lib.search(q, limit=limit) if q else ([], 0)
        if not lib_hits and title:
            lib_hits, _ = self.lib.search(title, limit=limit)
        out = {"in_library": [self._item_out(h, brief=True) for h in lib_hits], "candidates": []}
        if registries:
            try:
                cands = self.resolver.search(query=query, title=title, author=author, year=year, rows=limit)
            except HttpError as e:
                cands = [{"error": str(e)}]
            for c in cands:
                if "error" in c:
                    out.setdefault("errors", []).append(c["error"])
                    continue
                csl = c["csl"]
                dups = self.lib.find_duplicates_of(csl, strong_only=True)
                out["candidates"].append({
                    "title": strip_markup(csl.get("title", "")), "authors": "; ".join(
                        (n.get("family") or n.get("literal") or "") + (", " + n["given"] if n.get("given") else "")
                        for n in csl.get("author", [])[:6]) + (" et al." if len(csl.get("author", [])) > 6 else ""),
                    "year": (csl.get("issued") or {}).get("date-parts", [[None]])[0][0] if isinstance(csl.get("issued"), dict) else None,
                    "container": csl.get("container-title"), "volume": csl.get("volume"), "page": csl.get("page"),
                    "type": csl.get("type"), "DOI": csl.get("DOI"), "source": c["source"],
                    "confidence": c.get("confidence"), "match": c.get("match"),
                    "in_library_as": dups[0][0]["citekey"] if dups else None,
                    "add_with": csl.get("DOI") or (csl.get("URL") if c["source"] == "ads" else None),
                })
        return out

    # ---------------------------------------------------------- verification
    def verify(self, refs: Iterable[Any] | None = None, *, collection: str | None = None, everything: bool = False,
               only_unchecked: bool = False, apply_safe: bool | str = False, background_over: int = 25) -> dict:
        if everything:
            ids = [r[0] for r in self.lib.q("SELECT id FROM items WHERE deleted = 0" +
                                            (" AND verify_status IN ('unchecked','error')" if only_unchecked else ""))]
        elif collection:
            ids = self.lib.collection_item_ids(collection)
        else:
            ids = []
            for r in refs or []:
                iid = self.lib.resolve_id(r)
                if iid is None:
                    raise NotFound(f"No item '{r}' in the library")
                ids.append(iid)
        workers = int(self.cfg.get("verify_concurrency", 3) or 3)
        if len(ids) > background_over:
            def run(job):
                res = self.verifier.verify_many(ids, apply_safe=apply_safe, workers=workers,
                                                progress=lambda d, t, it: job.update(d, t, f"@{it.get('citekey', '')}"),
                                                should_stop=lambda: job.cancel_requested)
                self.changed()
                return res
            job = self.jobs.start(f"Verify {len(ids)} references", run)
            return {"background_job": job.id, "count": len(ids),
                    "message": f"Verifying {len(ids)} references in the background; check progress with the job id"}
        results = []
        for iid in ids:
            try:
                it = self.verifier.verify_and_store(iid, apply_safe=apply_safe)
            except Exception as e:
                self.lib.set_verification(iid, "error", {"summary": str(e)}, [])
                it = self.lib.get(iid)
            results.append(self.verification_out(it))
        self.changed()
        return {"results": results}

    def verification_out(self, it: dict) -> dict:
        d = it.get("verify_details") or {}
        return {"citekey": it["citekey"], "title": strip_markup(it["csl"].get("title", "")), "status": it["verify_status"],
                "meaning": describe_status(it["verify_status"]), "summary": d.get("summary"), "issues": d.get("issues", []),
                "suggestions": [{k: v for k, v in s.items() if k in ("id", "kind", "field", "current", "proposed", "safe", "correction", "keepable", "reason")}
                                for s in it.get("suggestions") or []]}

    def apply_fixes(self, ref: Any, which: str | list[str] = "safe", keep: Iterable[str] = ()) -> dict:
        keep = [k for k in keep or [] if k]
        if keep:
            self.verifier.accept(ref, keep, reverify=False)
        it = self.verifier.apply(ref, which) if which else self.lib.require(ref)
        if keep and not which:
            it = self.verifier.verify_and_store(ref)
        self.changed()
        return self.verification_out(it)

    # ---------------------------------------------------------- import / LaTeX
    def import_bibfile(self, path: str, collection: str | None = None, verify: bool = True) -> dict:
        """Import a .bib/.ris/CSL-JSON file and (by default) check every new entry against the registries."""
        from .importers import import_file
        rep = import_file(self.lib, path, collection=collection, attach=self.attach_file)
        keys = [a["citekey"] for a in rep["added"]]
        if verify and keys:
            rep["verification"] = self.verify(keys)
        self.changed()
        return rep

    def check_latex(self, tex_path: str, *, write_bib: str | None = None, biblatex: bool = False,
                    overwrite: bool = False, import_missing: bool = False, collection: str | None = None) -> dict:
        """Audit a .tex file. With import_missing, cited entries found only in the document's own .bib are imported
        (keeping their keys) and verified first, so every citation ends up checked."""
        from .latex import check_tex, import_missing_cited
        imported = None
        if import_missing:
            imported = import_missing_cited(self.lib, tex_path, collection=collection, attach=self.attach_file)
            keys = [a["citekey"] for a in imported["added"]]
            if keys and len(keys) <= 40:
                out = self.verify(keys, background_over=10**9)
                imported["verification"] = {"checked": len(keys), "by_status": _count_status(out)}
            elif keys:  # many: check in the background; run check_latex again when the job finishes
                imported["verification"] = self.verify(keys, background_over=0)
            self.changed()
        rep = check_tex(self.lib, tex_path, write_bib=write_bib, flavor="biblatex" if biblatex else "bibtex",
                        ascii_only=bool(self.cfg.get("bibtex_ascii")), protected=self.cfg.get("protected_words") or [],
                        overwrite=overwrite)
        if imported is not None:
            rep["imported"] = {k: imported[k] for k in ("added", "already_in_library", "aliases_added", "key_conflicts",
                                                         "still_missing", "verification", "attached", "missing_files",
                                                         "refused") if k in imported}
        return rep

    # --------------------------------------------------------------- export
    def items_for(self, keys: Iterable[str] | None = None, collection: str | None = None) -> list[dict]:
        if keys:
            out = []
            for k in keys:
                it = self.lib.get(k, full=True)
                if not it:
                    raise NotFound(f"No item '{k}' in the library")
                out.append(it)
            return out
        if collection:
            return list(self.lib.iter_items(ids=self.lib.collection_item_ids(collection)))
        return list(self.lib.iter_items())

    def export(self, fmt: str = "bibtex", keys: Iterable[str] | None = None, collection: str | None = None,
               path: str | None = None) -> dict:
        items = self.items_for(keys, collection)
        fmt = fmt.lower()
        if fmt in ("bibtex", "bib", "biblatex"):
            text = to_bibtex(items, flavor="biblatex" if fmt == "biblatex" else "bibtex",
                             ascii_only=bool(self.cfg.get("bibtex_ascii")), protected=self.cfg.get("protected_words") or [])
            ext = ".bib"
        elif fmt in ("csljson", "json", "csl-json"):
            text, ext = to_csljson(items), ".json"
        elif fmt == "ris":
            text, ext = to_ris(items), ".ris"
        else:
            raise ValueError("format must be bibtex, biblatex, csljson, or ris")
        out = {"format": fmt, "count": len(items)}
        if path:
            p = Path(path).expanduser()
            if p.is_dir():
                p = p / f"references{ext}"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            out["path"] = str(p)
        else:
            out["text"] = text
        return out

    # ---------------------------------------------------------------- views
    def _item_out(self, it: dict, brief: bool = False) -> dict:
        s = summary(it)
        if brief:
            return s
        d = it.get("verify_details") or {}
        s.update({"verification": d.get("summary"), "meaning": describe_status(it["verify_status"]),
                  "aliases": it.get("aliases", []), "collections": [c["path"] for c in it.get("collections", [])],
                  "tags": it.get("tags", [])})
        return s

    def item_detail(self, ref: Any, include_abstract: bool = True, include_notes: bool = True) -> dict:
        it = self.lib.require(ref)
        csl = dict(it["csl"])
        if not include_abstract:
            csl.pop("abstract", None)
        out = {"citekey": it["citekey"], "aliases": it["aliases"], "csl": csl, "status": it["verify_status"],
               "meaning": describe_status(it["verify_status"]), "verification": it.get("verify_details"),
               "suggestions": it.get("suggestions"), "collections": [c["path"] for c in it["collections"]],
               "tags": it["tags"], "attachments": [{"id": a["id"], "title": a["title"], "path": a["path"], "url": a["url"],
                                                    "link_mode": a.get("link_mode"), "from_zotero": a.get("from_zotero", False),
                                                    "has_fulltext": bool(a.get("fulltext_path") or (a.get("path") or "").lower().endswith(".pdf"))}
                                                   for a in it["attachments"]],
               "date_added": it["date_added"], "source": it["source"]}
        if include_notes:
            out["notes"] = [strip_markup(n["html"])[:3000] for n in it["notes"]]
        return out


# ------------------------------------------------------------ attaching local PDFs
MAX_ATTACH_BYTES = 200 * 1024 * 1024
_STOP = {"a", "an", "the", "of", "on", "in", "and", "for", "from", "to", "at", "by", "with", "as", "its", "via", "into",
         "or", "is", "are"}
_LIGATURES = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl", "\ufb05": "st",
              "\ufb06": "st"}
# Right-paper thresholds (see check_pdf_matches). Calibrated on 15 real papers whose titles share many words
# (Mars crater degradation): every right PDF scored 1.00 pair coverage, every wrong pairing 0.53 or less, and a
# plain bag-of-words test scored 1.00 for two wrong pairings, which is why pairs of adjacent title words are used.
PAIR_COVERAGE_ALONE = 0.75       # most of the title's word pairs appear: tolerates a couple of OCR-damaged words
PAIR_COVERAGE_WITH_AUTHOR = 0.6  # first author's family name found too: a little more damage allowed
MIN_TEXT_CHARS = 20              # fewer letters/digits than this in the first pages = no text layer (a scan)


def _norm_tokens(text: str) -> list[str]:
    """Words of extracted PDF text for matching: ligatures expanded, words hyphenated across a line break joined,
    NFKD-folded to lowercase ASCII, punctuation dropped."""
    for a, b in _LIGATURES.items():
        text = text.replace(a, b)
    text = re.sub(r"(\w)[-\u00ad\u2010\u2011]\s*\n\s*(\w)", r"\1\2", text)
    return re.sub(r"[^a-z0-9]+", " ", fold(text)).split()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _first_pages_text(path: Path, pages: int = 3) -> str:
    from .fulltext import _pdf_text
    log = logging.getLogger("pypdf")  # font warnings from odd PDFs would drown the CLI output
    level = log.level
    log.setLevel(logging.ERROR)
    try:
        return _pdf_text(path, max_pages=pages)
    finally:
        log.setLevel(level)


def check_pdf_matches(csl: dict, text: str) -> dict:
    """Is this PDF text (its first pages) the paper this CSL record describes?

    Matching is on pairs of adjacent significant title words (stopwords dropped), each looked for in the text with
    spaces removed, so line breaks, hyphenation, and extractors that run words together ('JournalofGeophysical')
    don't matter. Pairs are used rather than single words because papers on the same subject share most title words
    but rarely their order. The check passes when the whole title appears, when at least PAIR_COVERAGE_ALONE of the
    pairs appear, or when the first author's family name appears and at least PAIR_COVERAGE_WITH_AUTHOR of the pairs
    do. Titles with fewer than three significant words need every word plus the first author.

    Returns {"status": "passed" | "failed" | "no_text" | "no_title", "ok": bool, "message", ...details}."""
    title = strip_markup(csl.get("title") or "")
    au = (csl.get("author") or csl.get("editor") or [{}])[0]
    family = au.get("family") or au.get("literal") or ""
    tokens = _norm_tokens(text or "")
    flat = "".join(tokens)
    flat_nostop = "".join(t for t in tokens if t not in _STOP)
    base = {"title": title, "first_author": family}
    if len(flat) < MIN_TEXT_CHARS:
        return {**base, "status": "no_text", "ok": True,
                "message": "The PDF has no text layer (probably a scan), so Rumil could not check it is the right paper"}
    if not title:
        return {**base, "status": "no_title", "ok": True,
                "message": "The reference has no title, so Rumil could not check the PDF is the right paper"}
    words = _norm_tokens(title)
    sig = [w for w in words if w not in _STOP] or words
    fam = name_key(family)
    author_found = bool(fam) and fam in flat
    whole = "".join(words)
    if len(whole) >= 12 and whole in flat:
        return {**base, "status": "passed", "ok": True, "title_found": True, "author_found": author_found,
                "message": "The title appears in the PDF"}
    pairs = [(a, b) for a, b in zip(sig, sig[1:])]
    if len(sig) >= 3:
        found = [p for p in pairs if p[0] + p[1] in flat or p[0] + p[1] in flat_nostop]
        cov = len(found) / len(pairs)
        ok = cov >= PAIR_COVERAGE_ALONE or (author_found and cov >= PAIR_COVERAGE_WITH_AUTHOR)
        missing = [" ".join(p) for p in pairs if p not in found]
        detail = {"title_pairs_found": f"{len(found)}/{len(pairs)}", "author_found": author_found}
    else:
        tokset = set(tokens)
        missing = [w for w in sig if w not in tokset]
        cov = 1 - len(missing) / len(sig)
        ok = not missing and author_found
        detail = {"title_words_found": f"{len(sig) - len(missing)}/{len(sig)}", "author_found": author_found}
    if ok:
        return {**base, "status": "passed", "ok": True, **detail,
                "message": f"Most of the title ({cov:.0%}) appears in the PDF" + (" with the first author" if author_found else "")}
    msg = (f"This PDF does not look like '{title[:120]}'" + (f" ({family})" if family else "") +
           f": looked for the title in its first pages and found {cov:.0%} of it"
           + (f" (missing: {', '.join(missing[:6])})" if missing else "")
           + ("; first author found" if author_found else ("; first author not found" if family else "")))
    return {**base, "status": "failed", "ok": False, **detail, "missing": missing[:12], "message": msg}


def _count_status(verify_out: dict) -> dict:
    counts: dict[str, int] = {}
    for r in verify_out.get("results", []):
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts
