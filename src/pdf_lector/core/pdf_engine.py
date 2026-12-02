"""High-performance PDFium rendering engine with bounded LRU cache and async QThreadPool workers."""

from __future__ import annotations

from collections import OrderedDict
import ctypes
from dataclasses import dataclass
import math
from pathlib import Path
import re
import threading
from typing import Callable
from urllib.parse import urlparse
import uuid

from PySide6.QtCore import QObject, QRunnable, Signal
from PySide6.QtGui import QImage


@dataclass(frozen=True)
class TocItem:
    """Normalized Table of Contents entry extracted from a PDF outline."""

    title: str
    page_index: int
    level: int


@dataclass(frozen=True)
class WordBox:
    """Extracted PDF word with unrotated PDF user-space bounding box (x0, y0, x1, y1)."""

    word: str
    rect_pdf: tuple[float, float, float, float]
    char_start: int = 0
    char_end: int = 0
    page_index: int = 0


@dataclass(frozen=True)
class SearchHit:
    """Single PDF text search match with unrotated PDF bounding rect and snippet."""

    page_index: int
    rect_pdf: tuple[float, float, float, float]
    snippet: str = ""


@dataclass(frozen=True)
class PdfLink:
    """Clickable PDF hyperlink (external URI or internal page destination)."""

    page_index: int
    rect_pdf: tuple[float, float, float, float]
    uri: str = ""
    target_page: int | None = None


def is_safe_pdf_uri(uri: str) -> bool:
    """Allow only safe external link schemes (http, https, mailto); reject script/file/UNC URIs."""
    clean = (uri or "").strip()
    if not clean or clean.startswith(("/", "\\")):
        return False
    try:
        parsed = urlparse(clean)
    except Exception:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https"):
        return bool(parsed.netloc)
    if scheme == "mailto":
        return bool(parsed.path)
    return False


class RenderSignals(QObject):
    """Qt signals emitted from background PDF render tasks (connect with Qt.QueuedConnection)."""

    rendered = Signal(str, int, float, int, QImage)
    failed = Signal(str, int, str)


class ThumbnailSignals(QObject):
    """Qt signals emitted from background thumbnail render tasks (connect with Qt.QueuedConnection)."""

    rendered = Signal(str, int, QImage)
    failed = Signal(str, int, str)


class AsyncPageRenderTask(QRunnable):
    """Background worker that renders a single PDF page without freezing the UI thread."""

    def __init__(
        self,
        session: PdfDocumentSession,
        doc_id: str,
        page_index: int,
        scale: float,
        rotation: int,
        *,
        draw_annots: bool = True,
        is_stale_fn: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.session = session
        self.doc_id = doc_id
        self.page_index = page_index
        self.scale = scale
        self.rotation = rotation
        self.draw_annots = bool(draw_annots)
        self._is_stale_fn = is_stale_fn
        self.signals = RenderSignals()

    def run(self) -> None:
        try:
            if self._is_stale_fn is not None and self._is_stale_fn():
                return
            img = self.session.render_page(
                self.page_index,
                scale=self.scale,
                rotation=self.rotation,
                draw_annots=self.draw_annots,
            )
            if self._is_stale_fn is not None and self._is_stale_fn():
                return
            self.signals.rendered.emit(self.doc_id, self.page_index, self.scale, self.rotation, img)
        except Exception as exc:
            self.signals.failed.emit(self.doc_id, self.page_index, str(exc))


class AsyncThumbnailRenderTask(QRunnable):
    """Background worker that renders a compact page thumbnail without blocking the UI thread."""

    def __init__(
        self,
        session: PdfDocumentSession,
        doc_id: str,
        page_index: int,
        *,
        width: int = 104,
        is_stale_fn: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.session = session
        self.doc_id = doc_id
        self.page_index = page_index
        self.width = max(48, int(width))
        self._is_stale_fn = is_stale_fn
        self.signals = ThumbnailSignals()

    def run(self) -> None:
        try:
            if self._is_stale_fn is not None and self._is_stale_fn():
                return
            img = self.session.render_thumbnail(self.page_index, width=self.width)
            if self._is_stale_fn is not None and self._is_stale_fn():
                return
            self.signals.rendered.emit(self.doc_id, self.page_index, img)
        except Exception as exc:
            self.signals.failed.emit(self.doc_id, self.page_index, str(exc))


class PdfDocumentSession:
    """Thread-safe wrapper around a PDFium document with a bounded LRU QImage cache."""

    def __init__(
        self,
        pdf_path: Path,
        *,
        max_cache_entries: int = 16,
        max_cache_bytes: int = 48 * 1024 * 1024,
    ) -> None:
        import pypdfium2 as pdfium

        self.pdf_path = Path(pdf_path)
        self.doc_id = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._pdf_bytes: bytes = b""
        if self.pdf_path.exists() and self.pdf_path.stat().st_size <= 16 * 1024 * 1024:
            self._pdf_bytes = self.pdf_path.read_bytes()
            self._doc = pdfium.PdfDocument(self._pdf_bytes)
        else:
            self._doc = pdfium.PdfDocument(str(self.pdf_path))
        self._max_entries = max(1, int(max_cache_entries))
        self._max_bytes = max(1024 * 1024, int(max_cache_bytes))
        self._cache: OrderedDict[tuple[int, int, int, int], QImage] = OrderedDict()
        self._cache_bytes = 0
        self._page_sizes_cache: dict[int, tuple[float, float]] = {}
        self._page_glyphs_cache: dict[int, tuple[list[tuple[int, str, float, float, float, float]], set[int]]] = {}
        self._closed = False

    @property
    def page_count(self) -> int:
        with self._lock:
            if self._closed:
                return 0
            return len(self._doc)

    @property
    def cache_count(self) -> int:
        with self._lock:
            return len(self._cache)

    @property
    def cache_bytes(self) -> int:
        with self._lock:
            return self._cache_bytes

    def _cache_key(
        self,
        page_index: int,
        scale: float,
        rotation: int,
        draw_annots: bool = True,
    ) -> tuple[int, int, int, int]:
        return (int(page_index), int(round(scale * 1000)), int(rotation % 360), 1 if draw_annots else 0)

    def _evict_if_needed(self) -> None:
        while self._cache and (len(self._cache) > self._max_entries or self._cache_bytes > self._max_bytes):
            _, oldest = self._cache.popitem(last=False)
            self._cache_bytes = max(0, self._cache_bytes - oldest.sizeInBytes())

    def get_cached_page(
        self,
        page_index: int,
        *,
        scale: float = 1.0,
        rotation: int = 0,
        draw_annots: bool = True,
    ) -> QImage | None:
        key = self._cache_key(page_index, scale, rotation, draw_annots=draw_annots)
        with self._lock:
            img = self._cache.get(key)
            if img is not None:
                self._cache.move_to_end(key)
            return img

    def render_page(
        self,
        page_index: int,
        *,
        scale: float = 1.0,
        rotation: int = 0,
        draw_annots: bool = True,
    ) -> QImage:
        """Render a PDF page to an owned QImage and store in the bounded LRU cache."""
        safe_scale = max(0.10, min(12.0, float(scale)))
        safe_rot = int(rotation) % 360
        want_annots = bool(draw_annots)
        key = self._cache_key(page_index, safe_scale, safe_rot, draw_annots=want_annots)

        with self._lock:
            if self._closed:
                raise RuntimeError("PdfDocumentSession is closed")
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                return cached

            if page_index < 0 or page_index >= len(self._doc):
                raise IndexError(f"Page index {page_index} out of range")

            page = self._doc[page_index]
            bitmap = None
            try:
                pw, ph = page.get_size()
                raster_scale = min(safe_scale, 4096.0 / max(1.0, float(pw), float(ph)))
                bitmap = page.render(scale=raster_scale, rotation=safe_rot, draw_annots=want_annots)
                pil_img = bitmap.to_pil().convert("RGBA")
                raw = pil_img.tobytes("raw", "RGBA")
                qimg = QImage(raw, pil_img.width, pil_img.height, pil_img.width * 4, QImage.Format.Format_RGBA8888).copy()
            finally:
                if bitmap is not None:
                    bitmap.close()
                page.close()

            self._cache[key] = qimg
            self._cache.move_to_end(key)
            self._cache_bytes += qimg.sizeInBytes()
            self._evict_if_needed()
            return qimg

    def render_thumbnail(self, page_index: int, *, width: int = 120) -> QImage:
        """Render a compact page thumbnail scaled to target pixel width."""
        pw, _ = self.get_page_size(page_index)
        scale = max(0.12, min(0.6, float(width) / max(100.0, float(pw))))
        return self.render_page(page_index, scale=scale, rotation=0)

    def set_cache_limits(self, *, max_entries: int, max_bytes: int) -> None:
        with self._lock:
            self._max_entries = max(1, int(max_entries))
            self._max_bytes = max(1024 * 1024, int(max_bytes))
            self._evict_if_needed()

    def trim_cache(self, *, max_entries: int | None = None, max_bytes: int | None = None) -> None:
        with self._lock:
            if max_entries is not None:
                self._max_entries = max(1, int(max_entries))
            if max_bytes is not None:
                self._max_bytes = max(1024 * 1024, int(max_bytes))
            self._evict_if_needed()

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._cache_bytes = 0

    def get_toc(self) -> list[TocItem]:
        """Extract native PDF outline (Table of Contents) via PDFium."""
        with self._lock:
            if self._closed:
                return []
            items: list[TocItem] = []
            try:
                for bm in self._doc.get_toc():
                    title = (bm.get_title() or "").strip()
                    dest = bm.get_dest()
                    page_idx = dest.get_index() if dest is not None else None
                    if title and page_idx is not None and 0 <= page_idx < len(self._doc):
                        items.append(TocItem(title=title, page_index=int(page_idx), level=max(0, int(bm.level))))
            except Exception:
                return []
            return items

    def extract_page_text(self, page_index: int) -> str:
        """Extract plain Unicode text from a single page using PDFium textpage."""
        with self._lock:
            if self._closed or page_index < 0 or page_index >= len(self._doc):
                return ""
            page = self._doc[page_index]
            tp = None
            try:
                tp = page.get_textpage()
                return tp.get_text_range() or ""
            except Exception:
                return ""
            finally:
                if tp is not None:
                    tp.close()
                page.close()

    def extract_page_words(self, page_index: int, *, limit: int = 18) -> list[str]:
        """Return deduplicated notable words on a page for quick Dictionary lookup chips."""
        text = self.extract_page_text(page_index)
        if not text:
            return []
        seen: set[str] = set()
        words: list[str] = []
        for match in re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]{4,}", text):
            lower = match.lower()
            if lower in seen:
                continue
            seen.add(lower)
            words.append(match)
            if len(words) >= limit:
                break
        return words

    def search_text(
        self,
        query: str,
        *,
        case_sensitive: bool = False,
        max_hits: int = 250,
    ) -> list[SearchHit]:
        """Search all pages for matching text occurrences using PDFium."""
        self._require_open()
        needle = str(query or "").strip()
        if not needle or max_hits <= 0:
            return []

        hits: list[SearchHit] = []
        assert self._doc is not None
        for page_index in range(len(self._doc)):
            if len(hits) >= max_hits:
                break
            page = self._doc[page_index]
            textpage = page.get_textpage()
            try:
                page_text = textpage.get_text_range() or ""
                searcher = textpage.search(
                    needle,
                    match_case=bool(case_sensitive),
                    match_whole_word=False,
                )
                while len(hits) < max_hits:
                    char_range = searcher.get_next()
                    if not char_range:
                        break
                    first_idx, count = int(char_range[0]), int(char_range[1])
                    if count <= 0:
                        continue
                    rect_boxes = []
                    for i in range(first_idx, first_idx + count):
                        try:
                            l, b, r, t = textpage.get_charbox(i)
                            rect_boxes.append((l, b, r, t))
                        except Exception:
                            pass
                    if not rect_boxes:
                        continue
                    x0 = min(b[0] for b in rect_boxes)
                    y0 = min(b[1] for b in rect_boxes)
                    x1 = max(b[2] for b in rect_boxes)
                    y1 = max(b[3] for b in rect_boxes)
                    start_ctx = max(0, first_idx - 24)
                    end_ctx = min(len(page_text), first_idx + count + 24)
                    snippet = " ".join(page_text[start_ctx:end_ctx].split())
                    hits.append(
                        SearchHit(
                            page_index=page_index,
                            rect_pdf=(float(x0), float(y0), float(x1), float(y1)),
                            snippet=snippet,
                        )
                    )
            finally:
                try:
                    textpage.close()
                except Exception:
                    pass
                try:
                    page.close()
                except Exception:
                    pass
        return hits

    def _require_open(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("PdfDocumentSession is closed")

    def get_page_size(self, page_index: int) -> tuple[float, float]:
        """Return unrotated PDF page size (width, height) in PDF points."""
        with self._lock:
            self._require_open()
            if page_index < 0 or page_index >= len(self._doc):
                raise IndexError(f"Page index {page_index} out of range")
            cached = self._page_sizes_cache.get(page_index)
            if cached is not None:
                return cached
            page = self._doc[page_index]
            try:
                w, h = page.get_size()
                sz = (float(w), float(h))
                self._page_sizes_cache[page_index] = sz
                return sz
            finally:
                page.close()

    def get_page_box(self, page_index: int) -> tuple[float, float, float, float]:
        """Return effective page origin and size (origin_x, origin_y, width, height) in PDF points."""
        with self._lock:
            self._require_open()
            if page_index < 0 or page_index >= len(self._doc):
                raise IndexError(f"Page index {page_index} out of range")
            page = self._doc[page_index]
            try:
                w, h = page.get_size()
                ox, oy = 0.0, 0.0
                try:
                    bx0, by0, bx1, by1 = page.get_bbox()
                    if bx1 > bx0 and by1 > by0:
                        ox, oy = float(bx0), float(by0)
                except Exception:
                    ox, oy = 0.0, 0.0
                return (ox, oy, float(w), float(h))
            finally:
                page.close()

    def get_page_word_boxes(self, page_index: int) -> list[WordBox]:
        """Extract contiguous alphanumeric words with PDF user-space bounding boxes."""
        import pypdfium2.raw as pdfium_raw

        with self._lock:
            self._require_open()
            if page_index < 0 or page_index >= len(self._doc):
                return []
            page = self._doc[page_index]
            tp = None
            try:
                tp = page.get_textpage()
                total_chars = int(tp.count_chars())
                if total_chars <= 0:
                    return []

                boxes: list[WordBox] = []
                buf: list[str] = []
                start_idx = -1
                min_l = min_b = math.inf
                max_r = max_t = -math.inf

                def _flush(end_idx: int) -> None:
                    nonlocal start_idx, min_l, min_b, max_r, max_t
                    if buf and math.isfinite(min_l) and max_r >= min_l and max_t >= min_b:
                        boxes.append(
                            WordBox(
                                word="".join(buf),
                                rect_pdf=(float(min_l), float(min_b), float(max_r), float(max_t)),
                                char_start=start_idx,
                                char_end=end_idx,
                                page_index=page_index,
                            )
                        )
                    buf.clear()
                    start_idx = -1
                    min_l = min_b = math.inf
                    max_r = max_t = -math.inf

                for idx in range(total_chars):
                    code = int(pdfium_raw.FPDFText_GetUnicode(tp.raw, idx))
                    ch = chr(code) if code > 0 else ""
                    if ch and ch.isalnum():
                        l, b, r, t = tp.get_charbox(idx)
                        if r <= l or t <= b:
                            l, b, r, t = tp.get_charbox(idx, loose=True)
                        if not buf:
                            start_idx = idx
                        buf.append(ch)
                        min_l = min(min_l, float(l))
                        min_b = min(min_b, float(b))
                        max_r = max(max_r, float(r))
                        max_t = max(max_t, float(t))
                    else:
                        if buf:
                            _flush(idx)
                if buf:
                    _flush(total_chars)
                return boxes
            finally:
                if tp is not None:
                    tp.close()
                page.close()

    def hit_test_word(
        self,
        page_index: int,
        x: float,
        y: float,
        *,
        rotation: int = 0,
        tolerance: float = 2.0,
    ) -> WordBox | None:
        """Hit-test a word at PDF user-space coordinates (x, y)."""
        del rotation  # Coordinates passed here are unrotated PDF user-space points.
        with self._lock:
            self._require_open()
            if page_index < 0 or page_index >= len(self._doc):
                return None

        boxes = self.get_page_word_boxes(page_index)
        if not boxes:
            return None

        tol = max(0.0, float(tolerance))
        exact_matches: list[tuple[float, WordBox]] = []
        tol_matches: list[tuple[float, WordBox]] = []

        for box in boxes:
            x0, y0, x1, y1 = box.rect_pdf
            cx = (x0 + x1) * 0.5
            cy = (y0 + y1) * 0.5
            dist2 = (x - cx) ** 2 + (y - cy) ** 2
            if x0 <= x <= x1 and y0 <= y <= y1:
                exact_matches.append((dist2, box))
            elif (x0 - tol) <= x <= (x1 + tol) and (y0 - tol) <= y <= (y1 + tol):
                tol_matches.append((dist2, box))

        if exact_matches:
            exact_matches.sort(key=lambda item: item[0])
            return exact_matches[0][1]
        if tol_matches:
            tol_matches.sort(key=lambda item: item[0])
            return tol_matches[0][1]
        return None

    def get_page_links(self, page_index: int) -> list[PdfLink]:
        """Extract explicit /Link annotations and detected web URLs for a PDF page."""
        import pypdfium2.raw as pdfium_c

        with self._lock:
            self._require_open()
            if page_index < 0 or page_index >= len(self._doc):
                return []
            page_total = len(self._doc)
            page = self._doc[page_index]
            tp = None
            weblinks = None
            links: list[PdfLink] = []
            try:
                # A. Explicit /Link annotations (URI + internal /GoTo destinations)
                start_pos = ctypes.c_int(0)
                link_annot = pdfium_c.FPDF_LINK()
                rect_c = pdfium_c.FS_RECTF()
                while pdfium_c.FPDFLink_Enumerate(page.raw, ctypes.byref(start_pos), ctypes.byref(link_annot)):
                    if not pdfium_c.FPDFLink_GetAnnotRect(link_annot, ctypes.byref(rect_c)):
                        continue
                    norm_rect = (
                        min(float(rect_c.left), float(rect_c.right)),
                        min(float(rect_c.bottom), float(rect_c.top)),
                        max(float(rect_c.left), float(rect_c.right)),
                        max(float(rect_c.bottom), float(rect_c.top)),
                    )
                    uri_val = ""
                    target_pg: int | None = None
                    action = pdfium_c.FPDFLink_GetAction(link_annot)
                    if action:
                        atype = int(pdfium_c.FPDFAction_GetType(action))
                        if atype == getattr(pdfium_c, "PDFACTION_URI", 3):
                            needed = int(pdfium_c.FPDFAction_GetURIPath(self._doc.raw, action, None, 0))
                            if needed > 0:
                                buf = ctypes.create_string_buffer(needed)
                                pdfium_c.FPDFAction_GetURIPath(self._doc.raw, action, buf, needed)
                                raw_uri = bytes(buf).split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
                                if is_safe_pdf_uri(raw_uri):
                                    uri_val = raw_uri
                        elif atype == getattr(pdfium_c, "PDFACTION_GOTO", 1):
                            dest = pdfium_c.FPDFAction_GetDest(self._doc.raw, action)
                            if dest:
                                idx = int(pdfium_c.FPDFDest_GetDestPageIndex(self._doc.raw, dest))
                                if 0 <= idx < page_total:
                                    target_pg = idx
                    if not uri_val and target_pg is None:
                        dest = pdfium_c.FPDFLink_GetDest(self._doc.raw, link_annot)
                        if dest:
                            idx = int(pdfium_c.FPDFDest_GetDestPageIndex(self._doc.raw, dest))
                            if 0 <= idx < page_total:
                                target_pg = idx
                    if uri_val or target_pg is not None:
                        links.append(
                            PdfLink(
                                page_index=page_index,
                                rect_pdf=norm_rect,
                                uri=uri_val,
                                target_page=target_pg,
                            )
                        )

                # B. Auto-detected plain-text web URLs via PDFium WebLinks
                tp = page.get_textpage()
                weblinks = pdfium_c.FPDFLink_LoadWebLinks(tp.raw)
                if weblinks:
                    wl_count = int(pdfium_c.FPDFLink_CountWebLinks(weblinks))
                    for w_idx in range(wl_count):
                        u_len = int(pdfium_c.FPDFLink_GetURL(weblinks, w_idx, None, 0))
                        if u_len <= 0:
                            continue
                        u_buf = (ctypes.c_ushort * u_len)()
                        pdfium_c.FPDFLink_GetURL(weblinks, w_idx, u_buf, u_len)
                        raw_url = bytes(u_buf).decode("utf-16-le", errors="ignore").rstrip("\x00").strip()
                        if raw_url.lower().startswith("www."):
                            raw_url = f"https://{raw_url}"
                        if not is_safe_pdf_uri(raw_url):
                            continue
                        r_count = int(pdfium_c.FPDFLink_CountRects(weblinks, w_idx))
                        for r_idx in range(r_count):
                            l = ctypes.c_double()
                            t = ctypes.c_double()
                            r = ctypes.c_double()
                            b = ctypes.c_double()
                            if pdfium_c.FPDFLink_GetRect(
                                weblinks, w_idx, r_idx, ctypes.byref(l), ctypes.byref(t), ctypes.byref(r), ctypes.byref(b)
                            ):
                                cand_rect = (
                                    min(float(l.value), float(r.value)),
                                    min(float(b.value), float(t.value)),
                                    max(float(l.value), float(r.value)),
                                    max(float(b.value), float(t.value)),
                                )
                                dup = any(
                                    ex.uri == raw_url
                                    and abs(ex.rect_pdf[0] - cand_rect[0]) < 3.0
                                    and abs(ex.rect_pdf[1] - cand_rect[1]) < 3.0
                                    for ex in links
                                )
                                if not dup:
                                    links.append(
                                        PdfLink(
                                            page_index=page_index,
                                            rect_pdf=cand_rect,
                                            uri=raw_url,
                                            target_page=None,
                                        )
                                    )
            except Exception:
                pass
            finally:
                if weblinks is not None:
                    try:
                        pdfium_c.FPDFLink_CloseWebLinks(weblinks)
                    except Exception:
                        pass
                if tp is not None:
                    try:
                        tp.close()
                    except Exception:
                        pass
                page.close()
            return links

    def _extract_page_glyphs(
        self,
        page_index: int,
    ) -> tuple[list[tuple[int, str, float, float, float, float]], set[int]]:
        """Extract and cache visible non-whitespace glyphs and explicit space indices for a page."""
        import pypdfium2.raw as pdfium_raw

        with self._lock:
            self._require_open()
            if page_index < 0 or page_index >= len(self._doc):
                return ([], set())
            cached = self._page_glyphs_cache.get(page_index)
            if cached is not None:
                return cached

            page = self._doc[page_index]
            tp = None
            glyphs: list[tuple[int, str, float, float, float, float]] = []
            space_indices: set[int] = set()
            try:
                tp = page.get_textpage()
                total_chars = int(tp.count_chars())
                for idx in range(total_chars):
                    code = int(pdfium_raw.FPDFText_GetUnicode(tp.raw, idx))
                    if code <= 0:
                        continue
                    ch = chr(code)
                    if ch in ("\r", "\n", "\u200b", "\ufeff"):
                        continue
                    if ch.isspace():
                        space_indices.add(idx)
                        continue
                    cl, cb, cr, ct = tp.get_charbox(idx, loose=True)
                    if cr <= cl or ct <= cb:
                        cl, cb, cr, ct = tp.get_charbox(idx)
                    if cr < cl or ct < cb:
                        continue
                    x0, y0 = float(min(cl, cr)), float(min(cb, ct))
                    x1, y1 = float(max(cl, cr)), float(max(cb, ct))
                    if (x1 - x0) <= 0.0 and (y1 - y0) <= 0.0:
                        continue
                    glyphs.append((idx, ch, x0, y0, x1, y1))
            finally:
                if tp is not None:
                    try:
                        tp.close()
                    except Exception:
                        pass
                page.close()

            result = (glyphs, space_indices)
            self._page_glyphs_cache[page_index] = result
            return result

    @staticmethod
    def _group_glyphs_into_visual_lines(
        glyphs: list[tuple[int, str, float, float, float, float]],
    ) -> list[list[tuple[int, str, float, float, float, float]]]:
        """Group glyphs into visual horizontal lines ordered top-to-bottom, each sorted left-to-right."""
        if not glyphs:
            return []

        ordered = sorted(glyphs, key=lambda g: (-((g[3] + g[5]) * 0.5), g[2], g[0]))
        bands: list[dict[str, object]] = []
        for g in ordered:
            _, _, _x0, y0, _x1, y1 = g
            cy = (y0 + y1) * 0.5
            gh = max(1.0, y1 - y0)
            matched: dict[str, object] | None = None
            best_dy = 1e9
            for b in bands:
                b_cy = float(b["cy"])  # type: ignore[arg-type]
                b_h = float(b["h"])  # type: ignore[arg-type]
                b_y0 = float(b["y0"])  # type: ignore[arg-type]
                b_y1 = float(b["y1"])  # type: ignore[arg-type]
                dy = abs(cy - b_cy)
                overlap = min(y1, b_y1) - max(y0, b_y0)
                min_h = max(1.0, min(gh, b_h))
                if (dy <= 0.55 * max(gh, b_h) or overlap >= 0.45 * min_h) and dy < best_dy:
                    best_dy = dy
                    matched = b
            if matched is None:
                bands.append({"cy": cy, "h": gh, "y0": y0, "y1": y1, "items": [g]})
            else:
                items = matched["items"]
                assert isinstance(items, list)
                items.append(g)
                n = len(items)
                matched["cy"] = (float(matched["cy"]) * (n - 1) + cy) / n  # type: ignore[arg-type]
                matched["h"] = max(float(matched["h"]), gh)  # type: ignore[arg-type]
                matched["y0"] = min(float(matched["y0"]), y0)  # type: ignore[arg-type]
                matched["y1"] = max(float(matched["y1"]), y1)  # type: ignore[arg-type]

        bands.sort(key=lambda b: -float(b["cy"]))  # type: ignore[arg-type]
        lines: list[list[tuple[int, str, float, float, float, float]]] = []
        for b in bands:
            items = b["items"]
            assert isinstance(items, list)
            items.sort(key=lambda g: (g[2], g[4], g[0]))
            lines.append(items)
        return lines

    @staticmethod
    def _order_lines_with_columns(
        lines: list[list[tuple[int, str, float, float, float, float]]],
    ) -> list[list[tuple[int, str, float, float, float, float]]]:
        """Split genuine 2-column prose blocks into column-major reading order while keeping tables row-major."""
        if len(lines) < 3:
            return lines

        split_candidates: list[tuple[int, int, float]] = []
        for li, line in enumerate(lines):
            if len(line) < 12:
                continue
            line_h = max(1.0, sum(max(1.0, g[5] - g[3]) for g in line) / len(line))
            gutter_min = max(24.0, 2.4 * line_h)
            best_gap = 0.0
            best_split = -1
            best_mid = 0.0
            for gi in range(len(line) - 1):
                gap = line[gi + 1][2] - line[gi][4]
                if gap >= gutter_min and gap > best_gap:
                    left_w = line[gi][4] - line[0][2]
                    right_w = line[-1][4] - line[gi + 1][2]
                    if left_w >= 110.0 and right_w >= 110.0:
                        best_gap = gap
                        best_split = gi + 1
                        best_mid = (line[gi][4] + line[gi + 1][2]) * 0.5
            if best_split > 0:
                split_candidates.append((li, best_split, best_mid))

        if len(split_candidates) < 3:
            return lines

        mids = sorted(m for _, _, m in split_candidates)
        ref_mid = mids[len(mids) // 2]
        split_map = {li: sp for li, sp, m in split_candidates if abs(m - ref_mid) <= 22.0}
        if len(split_map) < 3:
            return lines

        out: list[list[tuple[int, str, float, float, float, float]]] = []
        i = 0
        n = len(lines)
        while i < n:
            if i not in split_map:
                out.append(lines[i])
                i += 1
                continue
            j = i
            while j < n and j in split_map:
                j += 1
            if (j - i) >= 3:
                left_col = [lines[k][: split_map[k]] for k in range(i, j)]
                right_col = [lines[k][split_map[k] :] for k in range(i, j)]
                out.extend(left_col)
                out.extend(right_col)
            else:
                for k in range(i, j):
                    out.append(lines[k])
            i = j
        return out

    @staticmethod
    def _reconstruct_line_text(
        line_glyphs: list[tuple[int, str, float, float, float, float]],
        space_indices: set[int],
    ) -> str:
        """Reconstruct clean readable text for a single visual line with proper word spacing."""
        if not line_glyphs:
            return ""

        deduped: list[tuple[int, str, float, float, float, float]] = []
        for g in line_glyphs:
            if deduped:
                prev = deduped[-1]
                pw = max(1.0, prev[4] - prev[2])
                ph = max(1.0, prev[5] - prev[3])
                if g[1] == prev[1] and abs(g[2] - prev[2]) < 0.22 * pw and abs(g[3] - prev[3]) < 0.25 * ph:
                    continue
            deduped.append(g)

        widths = sorted(max(0.5, g[4] - g[2]) for g in deduped)
        med_w = widths[len(widths) // 2] if widths else 5.0
        line_h = max(1.0, sum(max(1.0, g[5] - g[3]) for g in deduped) / len(deduped))
        intra_run_thresh = max(0.30 * line_h, 0.45 * med_w)
        cross_run_thresh = max(0.18 * line_h, 0.28 * med_w)

        parts: list[str] = [deduped[0][1]]
        for idx in range(1, len(deduped)):
            prev = deduped[idx - 1]
            cur = deduped[idx]
            gap = cur[2] - prev[4]
            lo_ci, hi_ci = min(prev[0], cur[0]), max(prev[0], cur[0])
            has_explicit_space = (
                (hi_ci - lo_ci) <= 4
                and any(k in space_indices for k in range(lo_ci + 1, hi_ci))
            )
            if cur[0] == prev[0] + 1:
                needs_space = gap >= intra_run_thresh
            else:
                needs_space = (has_explicit_space and gap >= -0.15 * line_h) or (gap >= cross_run_thresh)
            if needs_space and parts and parts[-1] != " ":
                parts.append(" ")
            parts.append(cur[1])
        return "".join(parts).strip()

    @staticmethod
    def _line_bounds(
        line_glyphs: list[tuple[int, str, float, float, float, float]],
    ) -> tuple[float, float, float, float]:
        return (
            min(g[2] for g in line_glyphs),
            min(g[3] for g in line_glyphs),
            max(g[4] for g in line_glyphs),
            max(g[5] for g in line_glyphs),
        )

    def select_text_range(
        self,
        page_index: int,
        start_pdf: tuple[float, float],
        end_pdf: tuple[float, float],
    ) -> tuple[str, list[tuple[float, float, float, float]]]:
        """Select text following natural reading structure (line-by-line flow) from start_pdf to end_pdf."""
        glyphs, space_indices = self._extract_page_glyphs(page_index)
        if not glyphs:
            return ("", [])

        raw_lines = self._group_glyphs_into_visual_lines(glyphs)
        lines = self._order_lines_with_columns(raw_lines)
        if not lines:
            return ("", [])

        line_meta = [self._line_bounds(ln) for ln in lines]

        def _locate_cursor(pt: tuple[float, float]) -> tuple[int, int]:
            px, py = float(pt[0]), float(pt[1])
            best_li = 0
            best_key = (1e12, 1e12)
            for li, (lx0, ly0, lx1, ly1) in enumerate(line_meta):
                lh = max(1.0, ly1 - ly0)
                if (ly0 - 0.35 * lh) <= py <= (ly1 + 0.35 * lh):
                    dy = 0.0
                elif py > ly1:
                    dy = py - ly1
                else:
                    dy = ly0 - py
                if lx0 <= px <= lx1:
                    dx = 0.0
                elif px < lx0:
                    dx = lx0 - px
                else:
                    dx = px - lx1
                key = (dy, dx)
                if key < best_key:
                    best_key = key
                    best_li = li

            ln = lines[best_li]
            lx0, ly0, lx1, ly1 = line_meta[best_li]
            lh = max(1.0, ly1 - ly0)
            if py > ly1 + 0.55 * lh:
                return (best_li, 0)
            if py < ly0 - 0.55 * lh:
                return (best_li, len(ln))
            col = 0
            for g in ln:
                mid_x = (g[2] + g[4]) * 0.5
                if px > mid_x:
                    col += 1
                else:
                    break
            return (best_li, col)

        s_pos = _locate_cursor(start_pdf)
        e_pos = _locate_cursor(end_pdf)
        if e_pos < s_pos:
            s_pos, e_pos = e_pos, s_pos

        s_li, s_col = s_pos
        e_li, e_col = e_pos

        selected_texts: list[str] = []
        line_quads: list[tuple[float, float, float, float]] = []

        for li in range(s_li, e_li + 1):
            ln = lines[li]
            if s_li == e_li:
                seg = ln[s_col:e_col]
            elif li == s_li:
                seg = ln[s_col:]
            elif li == e_li:
                seg = ln[:e_col]
            else:
                seg = ln
            if not seg:
                continue
            txt = self._reconstruct_line_text(seg, space_indices)
            if txt:
                selected_texts.append(txt)
            line_quads.append(self._line_bounds(seg))

        return ("\n".join(selected_texts), line_quads)

    def select_text_in_rect(
        self,
        page_index: int,
        rect_pdf: tuple[float, float, float, float],
    ) -> tuple[str, list[tuple[float, float, float, float]]]:
        """Extract visually structured text (ordered top-to-bottom, left-to-right) intersecting rect_pdf."""
        glyphs, space_indices = self._extract_page_glyphs(page_index)
        if not glyphs:
            return ("", [])

        x0, y0, x1, y1 = (float(v) for v in rect_pdf)
        rx0, ry0, rx1, ry1 = min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
        pad = 1.0

        hit_glyphs = [
            g
            for g in glyphs
            if not (g[4] < (rx0 - pad) or g[2] > (rx1 + pad) or g[5] < (ry0 - pad) or g[3] > (ry1 + pad))
        ]
        if not hit_glyphs:
            return ("", [])

        lines = self._order_lines_with_columns(self._group_glyphs_into_visual_lines(hit_glyphs))
        selected_texts: list[str] = []
        line_quads: list[tuple[float, float, float, float]] = []
        for ln in lines:
            txt = self._reconstruct_line_text(ln, space_indices)
            if txt:
                selected_texts.append(txt)
            line_quads.append(self._line_bounds(ln))
        return ("\n".join(selected_texts), line_quads)

    def pdf_to_screen_point(
        self,
        page_index: int,
        x_pdf: float,
        y_pdf: float,
        *,
        scale: float = 1.0,
        rotation: int = 0,
    ) -> tuple[float, float]:
        """Map PDF user-space point to widget screen pixel coordinates under CW rotation."""
        ox, oy, w, h = self.get_page_box(page_index)
        u = float(x_pdf) - ox
        v = float(y_pdf) - oy
        s = max(0.05, float(scale))
        rot = int(rotation) % 360
        if rot == 90:
            return (v * s, u * s)
        if rot == 180:
            return ((w - u) * s, v * s)
        if rot == 270:
            return ((h - v) * s, (w - u) * s)
        return (u * s, (h - v) * s)

    def screen_to_pdf_point(
        self,
        page_index: int,
        sx: float,
        sy: float,
        *,
        scale: float = 1.0,
        rotation: int = 0,
    ) -> tuple[float, float]:
        """Map widget screen pixel coordinates to unrotated PDF user-space coordinates."""
        ox, oy, w, h = self.get_page_box(page_index)
        s = max(0.05, float(scale))
        rot = int(rotation) % 360
        if rot == 90:
            u, v = sy / s, sx / s
        elif rot == 180:
            u, v = w - sx / s, sy / s
        elif rot == 270:
            u, v = w - sy / s, h - sx / s
        else:
            u, v = sx / s, h - sy / s
        return (u + ox, v + oy)

    def pdf_to_screen_rect(
        self,
        page_index: int,
        rect_pdf: tuple[float, float, float, float],
        *,
        scale: float = 1.0,
        rotation: int = 0,
    ) -> tuple[float, float, float, float]:
        """Map a PDF user-space rectangle to normalized screen pixel coordinates."""
        x0, y0, x1, y1 = rect_pdf
        sx0, sy0 = self.pdf_to_screen_point(page_index, x0, y0, scale=scale, rotation=rotation)
        sx1, sy1 = self.pdf_to_screen_point(page_index, x1, y1, scale=scale, rotation=rotation)
        return (min(sx0, sx1), min(sy0, sy1), max(sx0, sx1), max(sy0, sy1))

    def screen_to_pdf_rect(
        self,
        page_index: int,
        rect_screen: tuple[float, float, float, float],
        *,
        scale: float = 1.0,
        rotation: int = 0,
    ) -> tuple[float, float, float, float]:
        """Map a screen pixel rectangle to normalized PDF user-space coordinates."""
        sx0, sy0, sx1, sy1 = rect_screen
        px0, py0 = self.screen_to_pdf_point(page_index, sx0, sy0, scale=scale, rotation=rotation)
        px1, py1 = self.screen_to_pdf_point(page_index, sx1, sy1, scale=scale, rotation=rotation)
        return (min(px0, px1), min(py0, py1), max(px0, px1), max(py0, py1))

    def hit_test_word_screen(
        self,
        page_index: int,
        sx: float,
        sy: float,
        *,
        scale: float = 1.0,
        rotation: int = 0,
        tolerance_px: float = 3.0,
    ) -> WordBox | None:
        """Hit-test a word from screen pixel coordinates under current zoom and CW rotation."""
        x_pdf, y_pdf = self.screen_to_pdf_point(page_index, sx, sy, scale=scale, rotation=rotation)
        tol_pdf = max(0.5, float(tolerance_px) / max(0.05, float(scale)))
        return self.hit_test_word(page_index, x_pdf, y_pdf, tolerance=tol_pdf)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._cache.clear()
            self._cache_bytes = 0
            self._page_sizes_cache.clear()
            self._page_glyphs_cache.clear()
            try:
                self._doc.close()
            except Exception:
                pass
            self._pdf_bytes = b""


def generate_sample_pdf(output_path: Path) -> Path:
    """Create a multi-page TRODAI specimen PDF using ReportLab for immediate live testing."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.pdfgen import canvas

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    c = canvas.Canvas(str(output_path), pagesize=LETTER)
    w, h = LETTER

    navy = colors.HexColor("#0A0F1D")
    cyan = colors.HexColor("#0EA5E9")
    crimson = colors.HexColor("#DC2626")
    slate = colors.HexColor("#475569")
    hairline = colors.HexColor("#CBD5E1")

    # Page 1: Architecture Cover
    c.setFillColor(navy)
    c.rect(0, h - 135, w, 135, stroke=0, fill=1)
    c.setFillColor(cyan)
    c.rect(0, h - 139, w, 4, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 24)
    c.drawString(54, h - 68, "PDF Lector by TRODAI")
    c.setFont("Helvetica", 11)
    c.drawString(54, h - 92, "Documento de Prueba Arquitectonico · Motor PDFium + Theme Studio")
    c.setFillColor(crimson)
    c.rect(54, h - 114, 72, 3, stroke=0, fill=1)

    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 14)
    c.drawString(54, h - 190, "1. Lectura Nitida con Fondos Personalizables")
    c.setFillColor(slate)
    c.setFont("Helvetica", 11)
    lines = [
        "Este documento multipagina permite validar en tiempo real el rendimiento de PDFium,",
        "la nitidez tipografica sobre fondos personalizados, el control de zoom y la barra",
        "de miniaturas lateral sin afectar el contenido de la hoja.",
        "",
        "Caracteristicas verificadas en este prototipo:",
        "  - Pantalla de carga temporal tipo Adobe con logotipo de la app y sello by TRODAI.",
        "  - Hub modular con las 8 categorias de herramientas PDF e iconos 100% poligonales.",
        "  - Theme Studio en vivo: fotos locales (PNG/JPG/WebP), GIF/WebP animado y Motion.",
        "  - Velo automatico (Auto-Scrim) y guardia de bateria/rendimiento en Windows 11.",
    ]
    y = h - 220
    for line in lines:
        c.drawString(54, y, line)
        y -= 18

    c.setStrokeColor(hairline)
    c.rect(54, 90, w - 108, 120, stroke=1, fill=0)
    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(72, 185, "Garantias de Privacidad y Seguridad Local")
    c.setFillColor(slate)
    c.setFont("Helvetica", 10)
    c.drawString(72, 162, "Procesamiento 100% local · Bloqueo de rutas UNC y URLs externas en temas")
    c.drawString(72, 145, "Cero telemetria oculta · Cache LRU acotada de paginas para bajo uso de RAM")
    c.setFont("Helvetica", 9)
    c.drawRightString(w - 54, 42, "TRODAI · Pagina 1 de 4")
    c.bookmarkPage("toc_p1")
    c.addOutlineEntry("1. Lectura nitida y privacidad local", "toc_p1", level=0, closed=False)
    c.showPage()

    # Page 2: Technical Summary Table
    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(54, h - 72, "2. Matriz Modular de Rendimiento y UX")
    c.setStrokeColor(cyan)
    c.line(54, h - 82, w - 54, h - 82)

    rows = [
        ("Componente", "Tecnologia / Estrategia", "Objetivo"),
        ("Renderizado PDF", "pypdfium2 + Cache LRU (64 MB)", "Scroll y zoom fluidos"),
        ("Arranque", "Splash visual + carga diferida", "Primer fotograma < 300 ms"),
        ("Temas & Motion", "QPainter 60 FPS + QMovie + Pillow", "Banners propios con Auto-Scrim"),
        ("Seguridad", "PathGuard local + Win32 Chrome", "Sin fugas UNC ni telemetria"),
    ]
    y = h - 130
    for idx, (col1, col2, col3) in enumerate(rows):
        if idx == 0:
            c.setFillColor(navy)
            c.rect(54, y - 8, w - 108, 26, stroke=0, fill=1)
            c.setFillColor(colors.white)
            c.setFont("Helvetica-Bold", 10)
        else:
            c.setStrokeColor(hairline)
            c.rect(54, y - 8, w - 108, 26, stroke=1, fill=0)
            c.setFillColor(navy)
            c.setFont("Helvetica", 10)
        c.drawString(64, y, col1)
        c.drawString(195, y, col2)
        c.drawString(410, y, col3)
        y -= 30

    c.setFillColor(slate)
    c.setFont("Helvetica", 9)
    c.drawRightString(w - 54, 42, "TRODAI · Pagina 2 de 4")
    c.bookmarkPage("toc_p2")
    c.addOutlineEntry("2. Matriz modular de rendimiento", "toc_p2", level=0, closed=False)
    c.showPage()

    # Page 3: Sample Invoice Layout (preview for Facturas module)
    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(54, h - 72, "3. Ejemplo Visual: Factura Electronica Estructurada")
    c.setStrokeColor(hairline)
    c.rect(54, h - 320, w - 108, 220, stroke=1, fill=0)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(72, h - 125, "EMISOR: TRODAI ANALITICA & GOBERNANZA S.A.S.")
    c.setFont("Helvetica", 10)
    c.setFillColor(slate)
    c.drawString(72, h - 145, "Perfil compatible: Colombia DIAN UBL 2.1 / Internacional Factur-X EN 16931")
    c.drawString(72, h - 170, "Concepto: Licencia Empresarial Soporte PDF Lector + Modulo MCP")
    c.drawString(72, h - 190, "Subtotal: $ 2,400,000   |   IVA (19%): $ 456,000   |   Total: $ 2,856,000")
    c.setFillColor(navy)
    c.rect(w - 155, h - 295, 75, 75, stroke=1, fill=0)
    c.setFont("Helvetica", 8)
    c.drawCentredString(w - 117, h - 260, "QR / CUFE")
    c.setFillColor(slate)
    c.setFont("Helvetica", 9)
    c.drawRightString(w - 54, 42, "TRODAI · Pagina 3 de 4")
    c.bookmarkPage("toc_p3")
    c.addOutlineEntry("3. Factura electronica estructurada", "toc_p3", level=0, closed=False)
    c.addOutlineEntry("3.1 Perfil DIAN UBL 2.1 / Factur-X", "toc_p3", level=1, closed=False)
    c.showPage()

    # Page 4: Notes & Contrast Test
    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(54, h - 72, "4. Prueba de Contraste, Rotacion y Zoom")
    c.setFillColor(slate)
    c.setFont("Helvetica", 11)
    c.drawString(54, h - 110, "Usa los controles del Visor para girar esta pagina, acercar o alternar el fondo exterior.")
    c.setStrokeColor(crimson)
    c.setLineWidth(2)
    c.rect(54, h - 260, 220, 110, stroke=1, fill=0)
    c.setStrokeColor(cyan)
    c.rect(310, h - 260, 220, 110, stroke=1, fill=0)
    c.setFillColor(navy)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(74, h - 195, "Acento PDF Lector (#DC2626)")
    c.drawString(330, h - 195, "Acento TRODAI (#0EA5E9)")
    c.setFillColor(slate)
    c.setFont("Helvetica", 9)
    c.drawRightString(w - 54, 42, "TRODAI · Pagina 4 de 4")
    c.bookmarkPage("toc_p4")
    c.addOutlineEntry("4. Contraste, rotacion y diccionario", "toc_p4", level=0, closed=False)
    c.showPage()

    c.save()
    return output_path
