"""
Motor Corporativo Avançado — PDF Suite Pro v5.0 (100% Offline)

Módulos incluídos:
  1. Auto-Tarja LGPD Inteligente: detecção com validação matemática (CPF/CNPJ Módulo-11, Luhn),
     e-mails, telefones, CEPs, chaves PIX e termos personalizados + redação definitiva irreversível.
  2. Comparador Visual & Textual de 2 PDFs: diff linha a linha (`difflib`) + diff visual em pixels
     (Pillow) + geração automática de PDF Relatório de Alterações.
  3. Executor de Pipelines / Receitas em Cadeia: Mesclar -> Auto-Tarja LGPD -> Numeração ->
     Marca D'Água -> Comprimir v4.0 -> Proteger AES-256 -> Empacotar ZIP em 1 clique.
  4. Inspetor & Editor / Limpador de Metadados e Propriedades do PDF.
"""

import base64
import difflib
import io
import os
import re
import shutil
import tempfile

import fitz  # PyMuPDF
from PIL import Image, ImageChops

from pdf_compressor import compress_pdf_advanced
from zip_manager import create_smart_zip_archive

try:
    import pikepdf
    HAS_PIKEPDF = True
except ImportError:
    pikepdf = None
    HAS_PIKEPDF = False


def _hex_to_rgb(hex_str):
    if not hex_str:
        return (0.0, 0.0, 0.0)
    h = str(hex_str).strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) == 6:
        try:
            return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
        except ValueError:
            pass
    return (0.0, 0.0, 0.0)


# ==============================================================================
# 1. AUTO-TARJA LGPD INTELIGENTE (VALIDAÇÃO REAL CPF/CNPJ + REDAÇÃO IRREVERSÍVEL)
# ==============================================================================

def _is_valid_cpf(digits):
    if len(digits) != 11 or digits == digits[0] * 11:
        return False
    s1 = sum(int(digits[i]) * (10 - i) for i in range(9))
    d1 = (s1 * 10) % 11
    d1 = 0 if d1 == 10 else d1
    if d1 != int(digits[9]):
        return False
    s2 = sum(int(digits[i]) * (11 - i) for i in range(10))
    d2 = (s2 * 10) % 11
    d2 = 0 if d2 == 10 else d2
    return d2 == int(digits[10])


def _is_valid_cnpj(digits):
    if len(digits) != 14 or digits == digits[0] * 14:
        return False
    w1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    w2 = [6] + w1
    r1 = sum(int(digits[i]) * w1[i] for i in range(12)) % 11
    d1 = 0 if r1 < 2 else 11 - r1
    if d1 != int(digits[12]):
        return False
    r2 = sum(int(digits[i]) * w2[i] for i in range(13)) % 11
    d2 = 0 if r2 < 2 else 11 - r2
    return d2 == int(digits[13])


def _is_valid_luhn(digits):
    if not (13 <= len(digits) <= 19) or digits == digits[0] * len(digits):
        return False
    total = 0
    rev = digits[::-1]
    for idx, ch in enumerate(rev):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _mask_preview(category, text):
    t = text.strip()
    if category == "email" and "@" in t:
        user, dom = t.split("@", 1)
        return (user[:2] + "***@" + dom) if len(user) > 2 else ("***@" + dom)
    if len(t) <= 5:
        return "*" * len(t)
    return f"{t[:3]}{'*' * max(3, len(t) - 5)}{t[-2:]}"


_LGPD_PATTERNS = {
    "cpf": re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b"),
    "cnpj": re.compile(r"\b\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}\b"),
    "email": re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    "phone": re.compile(r"(?:\+?55\s?)?(?:\(\d{2}\)|\b\d{2})\s?(?:9\d{4}|\d{4})[\s\-]?\d{4}\b"),
    "cep": re.compile(r"\b\d{5}-\d{3}\b"),
    "card": re.compile(r"\b(?:\d{4}[\s\-]?){3}\d{4}\b"),
    "pix_uuid": re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
}

_LGPD_LABELS = {
    "cpf": "CPF",
    "cnpj": "CNPJ",
    "email": "E-mail",
    "phone": "Telefone",
    "cep": "CEP",
    "card": "Cartão",
    "pix_uuid": "Chave PIX (UUID)",
    "custom": "Termo Personalizado",
}


def scan_lgpd_sensitive_data(input_path, categories=None, custom_terms=None):
    """
    Varre o PDF inteiro localizando dados sensíveis (CPF, CNPJ, e-mail, telefone, CEP, cartão,
    chave PIX e termos personalizados) com coordenadas exatas em cada página.
    """
    enabled = set(categories or ["cpf", "cnpj", "email", "phone", "cep", "card", "pix_uuid"])
    custom_list = [t.strip() for t in (custom_terms or []) if t and t.strip()]

    doc = None
    try:
        doc = fitz.open(input_path)
        total_pages = len(doc)
        findings = []
        counts_by_cat = {}
        fid = 1

        for p_idx in range(total_pages):
            page = doc[p_idx]
            page_text = page.get_text("text") or ""
            if not page_text.strip():
                continue

            seen_on_page = set()  # (category, raw_match)

            for cat in ("cnpj", "cpf", "email", "phone", "cep", "card", "pix_uuid"):
                if cat not in enabled:
                    continue
                for m in _LGPD_PATTERNS[cat].finditer(page_text):
                    raw = m.group(0).strip()
                    digits = re.sub(r"\D", "", raw)

                    if cat == "cpf" and not _is_valid_cpf(digits):
                        continue
                    if cat == "cnpj" and not _is_valid_cnpj(digits):
                        continue
                    if cat == "card" and not _is_valid_luhn(digits):
                        continue
                    if cat == "phone":
                        # Evita falso positivo com CPF/CNPJ sem pontuação
                        if len(digits) == 11 and _is_valid_cpf(digits):
                            continue
                        if len(digits) < 10 or len(digits) > 13:
                            continue

                    key = (cat, raw)
                    if key in seen_on_page:
                        continue
                    seen_on_page.add(key)

                    rects = page.search_for(raw)
                    if not rects:
                        continue

                    rect_list = [[round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)] for r in rects]
                    findings.append({
                        "id": fid,
                        "category": cat,
                        "category_label": _LGPD_LABELS.get(cat, cat),
                        "page": p_idx + 1,
                        "text": raw,
                        "masked": _mask_preview(cat, raw),
                        "occurrences": len(rect_list),
                        "rects": rect_list,
                    })
                    counts_by_cat[cat] = counts_by_cat.get(cat, 0) + len(rect_list)
                    fid += 1

            # Termos personalizados definidos pelo usuário
            for term in custom_list:
                rects = page.search_for(term)
                if not rects:
                    continue
                rect_list = [[round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)] for r in rects]
                findings.append({
                    "id": fid,
                    "category": "custom",
                    "category_label": "Termo Personalizado",
                    "page": p_idx + 1,
                    "text": term,
                    "masked": _mask_preview("custom", term),
                    "occurrences": len(rect_list),
                    "rects": rect_list,
                })
                counts_by_cat["custom"] = counts_by_cat.get("custom", 0) + len(rect_list)
                fid += 1

        return {
            "total_pages": total_pages,
            "total_items": len(findings),
            "total_occurrences": sum(f["occurrences"] for f in findings),
            "counts_by_category": counts_by_cat,
            "findings": findings,
        }
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


def apply_lgpd_redactions(
    input_path,
    output_path,
    selections,
    fill_hex="#000000",
    label_text="",
    scrub_metadata=True,
    progress_callback=None,
):
    """
    Aplica redação definitiva (`add_redact_annot` + `apply_redactions`) sobre os retângulos
    aprovados pelo usuário, destruindo permanentemente o texto subjacente no stream do PDF.
    selections: [{"page": 1-based int, "rects": [[x0, y0, x1, y1], ...]}]
    """
    doc = None
    try:
        doc = fitz.open(input_path)
        fill_rgb = _hex_to_rgb(fill_hex)
        # Escolhe cor de texto de alto contraste sobre a tarja
        lum = 0.299 * fill_rgb[0] + 0.587 * fill_rgb[1] + 0.114 * fill_rgb[2]
        text_rgb = (1.0, 1.0, 1.0) if lum < 0.5 else (0.1, 0.1, 0.1)

        by_page = {}
        total_rects = 0
        for item in selections:
            p_idx = int(item.get("page", 1)) - 1
            if 0 <= p_idx < len(doc):
                for r in item.get("rects", []):
                    if len(r) == 4:
                        by_page.setdefault(p_idx, []).append(fitz.Rect(r[0] - 1, r[1] - 1, r[2] + 1, r[3] + 1))
                        total_rects += 1

        if total_rects == 0:
            raise ValueError("Nenhuma ocorrência selecionada para aplicar a tarja LGPD.")

        redact_img_mode = getattr(fitz, "PDF_REDACT_IMAGE_PIXELS", 2)
        pages_list = sorted(by_page.keys())
        for step, p_idx in enumerate(pages_list):
            if progress_callback:
                pct = 15 + int(((step + 1) / len(pages_list)) * 70)
                progress_callback(pct, f"Destruindo dados sensíveis na página {p_idx + 1}...")
            page = doc[p_idx]
            for rect in by_page[p_idx]:
                if label_text:
                    fs = max(6, min(10, int(rect.height * 0.65)))
                    page.add_redact_annot(
                        rect,
                        text=label_text,
                        fontname="helv",
                        fontsize=fs,
                        fill=fill_rgb,
                        text_color=text_rgb,
                        align=fitz.TEXT_ALIGN_CENTER,
                    )
                else:
                    page.add_redact_annot(rect, fill=fill_rgb)
            page.apply_redactions(images=redact_img_mode)

        if scrub_metadata:
            if progress_callback:
                progress_callback(90, "Limpando metadados ocultos e rastros de autoria...")
            try:
                doc.scrub(metadata=True, xml_metadata=True, thumbnails=True, clean_pages=True)
                cat = doc.pdf_catalog()
                for key in ("PieceInfo", "SpiderInfo", "Metadata"):
                    doc.xref_set_key(cat, key, "null")
            except Exception:
                pass

        doc.save(output_path, garbage=4, deflate=True, clean=True)
        total_pages = len(doc)
        doc.close()
        doc = None

        return {
            "redacted_occurrences": total_rects,
            "pages_affected": len(pages_list),
            "total_pages": total_pages,
            "metadata_scrubbed": bool(scrub_metadata),
            "final_size": os.path.getsize(output_path),
        }
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


# ==============================================================================
# 2. COMPARADOR VISUAL & TEXTUAL DE 2 PDFs (DIFF DE CONTRATOS E RELATÓRIOS)
# ==============================================================================

def _img_to_b64_jpeg(pil_img, max_w=640, quality=78):
    im = pil_img
    if im.width > max_w:
        ratio = max_w / im.width
        im = im.resize((max_w, max(1, int(im.height * ratio))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _build_visual_diff_image(img_a, img_b):
    """
    Compara duas páginas renderizadas pixel a pixel:
      - Áreas idênticas ficam em cinza suave para dar contexto;
      - Conteúdo apenas em A (removido) aparece em VERMELHO vivo;
      - Conteúdo apenas em B (adicionado) aparece em VERDE/AZUL vivo;
      - Conteúdo substituído aparece em MAGENTA forte.
    Retorna `(diff_pil_image, changed_pixel_pct)`.
    """
    w = max(img_a.width, img_b.width)
    h = max(img_a.height, img_b.height)

    can_a = Image.new("RGB", (w, h), (255, 255, 255))
    can_b = Image.new("RGB", (w, h), (255, 255, 255))
    can_a.paste(img_a, (0, 0))
    can_b.paste(img_b, (0, 0))

    raw_diff = ImageChops.difference(can_a, can_b)
    diff_gray = raw_diff.convert("L")
    # Máscara binária dos pixels que realmente mudaram (tolerância anti-aliasing = 22)
    mask = diff_gray.point(lambda v: 255 if v > 22 else 0)
    hist = mask.histogram()
    changed_px = hist[255] if len(hist) > 255 else 0
    total_px = max(1, w * h)
    changed_pct = round((changed_px / total_px) * 100.0, 2)

    # Fundo esmaecido da versão B + destaque em vermelho/azul para diferenças
    faded_b = Image.blend(can_b.convert("L").convert("RGB"), Image.new("RGB", (w, h), (255, 255, 255)), 0.58)

    if changed_px == 0:
        return faded_b, 0.0

    # Cria destaque visual colorido: onde A era mais escuro (removido) -> vermelho; onde B é mais escuro (adicionado) -> azul-esmeralda
    lum_a = can_a.convert("L")
    lum_b = can_b.convert("L")
    removed_only = ImageChops.subtract(lum_b, lum_a).point(lambda v: 255 if v > 22 else 0)
    added_only = ImageChops.subtract(lum_a, lum_b).point(lambda v: 255 if v > 22 else 0)

    out = faded_b.copy()
    red_layer = Image.new("RGB", (w, h), (225, 29, 72))      # Carmesim (removido)
    green_layer = Image.new("RGB", (w, h), (5, 150, 105))    # Esmeralda (adicionado)
    amber_layer = Image.new("RGB", (w, h), (234, 88, 12))    # Laranja (outra alteração)

    out.paste(amber_layer, (0, 0), mask)
    out.paste(red_layer, (0, 0), removed_only)
    out.paste(green_layer, (0, 0), added_only)

    return out, changed_pct


def compare_two_pdfs(path_a, path_b, report_pdf_path, name_a="Versão A", name_b="Versão B", progress_callback=None):
    """
    Executa comparação completa (Textual + Visual em pixels) página a página entre dois PDFs
    e gera um PDF executivo Relatório de Alterações pronto para download.
    """
    doc_a = None
    doc_b = None
    report = None
    try:
        doc_a = fitz.open(path_a)
        doc_b = fitz.open(path_b)

        pages_a = len(doc_a)
        pages_b = len(doc_b)
        max_pages = max(pages_a, pages_b)
        if max_pages == 0:
            raise ValueError("Os documentos PDF enviados estão vazios.")

        page_results = []
        changed_pages_count = 0
        total_added_lines = 0
        total_removed_lines = 0
        similarity_sum = 0.0
        report_diff_pages = []  # (page_num, diff_pil, img_a, img_b, summary_str)

        for i in range(max_pages):
            if progress_callback:
                pct = 10 + int(((i + 1) / max_pages) * 75)
                progress_callback(pct, f"Comparando página {i + 1} de {max_pages} (texto e pixels)...")

            has_a = i < pages_a
            has_b = i < pages_b

            txt_a = (doc_a[i].get_text("text") or "") if has_a else ""
            txt_b = (doc_b[i].get_text("text") or "") if has_b else ""

            lines_a = [ln.strip() for ln in txt_a.splitlines() if ln.strip()]
            lines_b = [ln.strip() for ln in txt_b.splitlines() if ln.strip()]

            matcher = difflib.SequenceMatcher(None, lines_a, lines_b)
            text_sim = round(matcher.ratio() * 100.0, 1) if (lines_a or lines_b) else 100.0

            diff_entries = []
            added_cnt = 0
            removed_cnt = 0
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag == "delete":
                    for ln in lines_a[i1:i2]:
                        diff_entries.append({"type": "removed", "text": ln})
                        removed_cnt += 1
                elif tag == "insert":
                    for ln in lines_b[j1:j2]:
                        diff_entries.append({"type": "added", "text": ln})
                        added_cnt += 1
                elif tag == "replace":
                    for ln in lines_a[i1:i2]:
                        diff_entries.append({"type": "removed", "text": ln})
                        removed_cnt += 1
                    for ln in lines_b[j1:j2]:
                        diff_entries.append({"type": "added", "text": ln})
                        added_cnt += 1

            # Renderização visual para Diff Pixel-a-Pixel
            dpi_cmp = 110
            if has_a:
                pix_a = doc_a[i].get_pixmap(dpi=dpi_cmp, alpha=False)
                img_a = Image.frombytes("RGB", [pix_a.width, pix_a.height], pix_a.samples)
            else:
                img_a = Image.new("RGB", (600, 840), (248, 250, 252))

            if has_b:
                pix_b = doc_b[i].get_pixmap(dpi=dpi_cmp, alpha=False)
                img_b = Image.frombytes("RGB", [pix_b.width, pix_b.height], pix_b.samples)
            else:
                img_b = Image.new("RGB", (600, 840), (248, 250, 252))

            diff_img, visual_diff_pct = _build_visual_diff_image(img_a, img_b)
            is_changed = (added_cnt > 0) or (removed_cnt > 0) or (visual_diff_pct >= 0.08) or (has_a != has_b)

            if is_changed:
                changed_pages_count += 1
            total_added_lines += added_cnt
            total_removed_lines += removed_cnt
            similarity_sum += text_sim

            status_label = "Igual"
            if not has_a:
                status_label = "Página Adicionada (só em B)"
            elif not has_b:
                status_label = "Página Removida (só em A)"
            elif is_changed:
                status_label = "Alterada"

            # Embute prévias visuais para até 25 páginas alteradas (mantém JSON leve e rápido)
            include_visuals = is_changed and len(report_diff_pages) < 25
            entry = {
                "page": i + 1,
                "status": status_label,
                "changed": is_changed,
                "text_similarity": text_sim,
                "visual_diff_pct": visual_diff_pct,
                "added_lines": added_cnt,
                "removed_lines": removed_cnt,
                "text_diff": diff_entries[:80],
                "img_a": _img_to_b64_jpeg(img_a, 520, 72) if include_visuals else None,
                "img_b": _img_to_b64_jpeg(img_b, 520, 72) if include_visuals else None,
                "img_diff": _img_to_b64_jpeg(diff_img, 620, 78) if include_visuals else None,
            }
            page_results.append(entry)

            if is_changed and len(report_diff_pages) < 40:
                report_diff_pages.append((i + 1, diff_img, status_label, added_cnt, removed_cnt, visual_diff_pct))

        overall_similarity = round(similarity_sum / max(1, max_pages), 1)

        # Gera PDF executivo Relatório de Alterações
        if progress_callback:
            progress_callback(90, "Gerando PDF Relatório de Alterações...")

        report = fitz.open()
        cover = report.new_page(width=595, height=842)
        cover.draw_rect(fitz.Rect(0, 0, 595, 110), color=(0.12, 0.25, 0.69), fill=(0.12, 0.25, 0.69))
        cover.insert_text(fitz.Point(36, 52), "RELATORIO DE COMPARACAO DE PDFs", fontsize=20, fontname="helv", color=(1, 1, 1))
        cover.insert_text(fitz.Point(36, 78), "PDF Suite Pro v5.0 — Analise Visual e Textual (100% Offline)", fontsize=10.5, fontname="helv", color=(0.85, 0.92, 1))

        summary_lines = [
            f"Documento A (Original): {name_a} ({pages_a} paginas)",
            f"Documento B (Revisado): {name_b} ({pages_b} paginas)",
            "",
            f"Paginas analisadas: {max_pages}",
            f"Paginas com alteracoes: {changed_pages_count}",
            f"Similaridade textual media: {overall_similarity}%",
            f"Linhas adicionadas (+): {total_added_lines}",
            f"Linhas removidas (-): {total_removed_lines}",
            "",
            "Legenda das paginas visuais a seguir:",
            "  - Vermelho: conteudo presente apenas na Versao A (removido)",
            "  - Verde: conteudo presente apenas na Versao B (adicionado)",
            "  - Laranja: alteracoes graficas / substituidas",
        ]
        y_cur = 148
        for ln in summary_lines:
            cover.insert_text(fitz.Point(36, y_cur), ln, fontsize=11, fontname="helv", color=(0.12, 0.16, 0.23))
            y_cur += 20

        for p_num, diff_pil, st_lbl, add_c, rem_c, v_pct in report_diff_pages:
            p = report.new_page(width=595, height=842)
            p.draw_rect(fitz.Rect(0, 0, 595, 44), color=(0.95, 0.96, 0.98), fill=(0.95, 0.96, 0.98))
            header_txt = f"Pagina {p_num} — {st_lbl} | +{add_c} / -{rem_c} linhas | Diff visual: {v_pct}%"
            p.insert_text(fitz.Point(24, 27), header_txt, fontsize=10.5, fontname="helv", color=(0.12, 0.25, 0.69))

            buf = io.BytesIO()
            diff_pil.convert("RGB").save(buf, format="JPEG", quality=82, optimize=True)
            p.insert_image(fitz.Rect(24, 56, 571, 818), stream=buf.getvalue(), keep_proportion=True)

        report.save(report_pdf_path, garbage=4, deflate=True)
        report.close()
        report = None

        return {
            "pages_a": pages_a,
            "pages_b": pages_b,
            "total_pages_compared": max_pages,
            "changed_pages": changed_pages_count,
            "identical_pages": max_pages - changed_pages_count,
            "overall_similarity": overall_similarity,
            "total_added_lines": total_added_lines,
            "total_removed_lines": total_removed_lines,
            "pages": page_results,
        }
    finally:
        for d in (doc_a, doc_b, report):
            if d is not None:
                try:
                    d.close()
                except Exception:
                    pass


# ==============================================================================
# 3. EXECUTOR DE RECEITAS / PIPELINES EM CADEIA (1 CLIQUE)
# ==============================================================================

def run_automation_pipeline(files_data, config, output_path, gs_bin=None, progress_callback=None):
    """
    Executa uma sequência encadeada de operações sobre 1 ou múltiplos PDFs sem downloads intermediários:
      1. merge (se >1 arquivo ou ativado)
      2. lgpd_auto (Auto-Tarja CPF/CNPJ/E-mail/Telefone)
      3. page_numbers (Rodapé "Página X de Y")
      4. watermark (Texto diagonal / mosaico / cabeçalho / rodapé)
      5. compress (Motor v4.0 — inclusive Tamanho Alvo em KB/MB!)
      6. protect (Criptografia AES-256)
      7. wrap_zip (Empacota resultado final em .ZIP com ou sem senha)
    Retorna `(final_filename, steps_log, final_stats)`.
    """
    work_dir = tempfile.mkdtemp(prefix="pipe_")
    steps_log = []
    try:
        orig_total_size = sum(os.path.getsize(f["path"]) for f in files_data if os.path.exists(f["path"]))
        base_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", os.path.splitext(files_data[0]["name"])[0]).strip(" ._") or "documento"

        cur_pdf = os.path.join(work_dir, "step0.pdf")

        # Etapa 1: Mesclar múltiplos PDFs (se houver > 1 arquivo)
        if len(files_data) > 1:
            if progress_callback:
                progress_callback(10, f"Etapa 1: Mesclando {len(files_data)} PDFs com sumário automático...")
            merged = fitz.open()
            toc = []
            offset = 0
            for f_item in files_data:
                src = fitz.open(f_item["path"])
                if len(src) > 0:
                    toc.append([1, os.path.splitext(f_item["name"])[0], offset + 1])
                    for entry in src.get_toc():
                        toc.append([entry[0] + 1, entry[1], entry[2] + offset])
                    merged.insert_pdf(src)
                    offset += len(src)
                src.close()
            if len(toc) > 1:
                try:
                    merged.set_toc(toc)
                except Exception:
                    pass
            merged.save(cur_pdf, garbage=4, deflate=True)
            merged_pages = len(merged)
            merged.close()
            steps_log.append(f"Mesclados {len(files_data)} arquivos ({merged_pages} páginas + sumário)")
        else:
            shutil.copy2(files_data[0]["path"], cur_pdf)

        # Etapa 2: Auto-Tarja LGPD
        if config.get("lgpd_enabled"):
            if progress_callback:
                progress_callback(26, "Etapa LGPD: Detectando e tarjando dados sensíveis (CPF/CNPJ/E-mail)...")
            cats = config.get("lgpd_categories") or ["cpf", "cnpj", "email", "phone"]
            custom_terms = config.get("lgpd_custom_terms") or []
            scan = scan_lgpd_sensitive_data(cur_pdf, categories=cats, custom_terms=custom_terms)
            if scan["findings"]:
                next_pdf = os.path.join(work_dir, "step_lgpd.pdf")
                st_lgpd = apply_lgpd_redactions(
                    cur_pdf,
                    next_pdf,
                    selections=scan["findings"],
                    fill_hex="#000000",
                    label_text=config.get("lgpd_label", ""),
                    scrub_metadata=True,
                )
                cur_pdf = next_pdf
                steps_log.append(f"Auto-Tarja LGPD: {st_lgpd['redacted_occurrences']} dado(s) destruído(s) em {st_lgpd['pages_affected']} página(s)")
            else:
                steps_log.append("Auto-Tarja LGPD: nenhum dado sensível encontrado")

        # Etapa 3: Numeração de Páginas
        if config.get("page_numbers_enabled"):
            if progress_callback:
                progress_callback(42, "Aplicando numeração de páginas no rodapé...")
            next_pdf = os.path.join(work_dir, "step_nums.pdf")
            doc = fitz.open(cur_pdf)
            tot = len(doc)
            for idx in range(tot):
                pg = doc[idx]
                r = pg.rect
                pg.insert_textbox(
                    fitz.Rect(0, r.height - 28, r.width, r.height - 8),
                    f"Página {idx + 1} de {tot}",
                    fontsize=9,
                    fontname="helv",
                    color=(0.35, 0.4, 0.48),
                    align=fitz.TEXT_ALIGN_CENTER,
                )
            doc.save(next_pdf, garbage=4, deflate=True)
            doc.close()
            cur_pdf = next_pdf
            steps_log.append(f"Numeração adicionada em {tot} página(s)")

        # Etapa 4: Marca D'Água
        if config.get("watermark_enabled"):
            wm_text = (config.get("watermark_text") or "CONFIDENCIAL").strip()
            wm_pos = config.get("watermark_position", "diagonal")
            wm_op = max(0.08, min(0.85, float(config.get("watermark_opacity", 0.22))))
            wm_rgb = _hex_to_rgb(config.get("watermark_color", "#1e40af"))
            if progress_callback:
                progress_callback(56, f"Aplicando marca d'água '{wm_text}'...")
            next_pdf = os.path.join(work_dir, "step_wm.pdf")
            doc = fitz.open(cur_pdf)
            for pg in doc:
                pw, ph = pg.rect.width, pg.rect.height
                if wm_pos == "header":
                    tw_s = fitz.get_text_length(wm_text, fontname="helv", fontsize=22)
                    pg.insert_text(fitz.Point((pw - tw_s) / 2, 42), wm_text, fontsize=22, fontname="helv", color=wm_rgb, fill_opacity=wm_op, overlay=True)
                elif wm_pos == "footer":
                    tw_s = fitz.get_text_length(wm_text, fontname="helv", fontsize=22)
                    pg.insert_text(fitz.Point((pw - tw_s) / 2, ph - 26), wm_text, fontsize=22, fontname="helv", color=wm_rgb, fill_opacity=wm_op, overlay=True)
                else:
                    fs = 42
                    tw = fitz.get_text_length(wm_text, fontname="helv", fontsize=fs)
                    cx, cy = pw / 2, ph / 2
                    pg.insert_text(
                        fitz.Point(cx - tw / 2, cy + fs * 0.3),
                        wm_text,
                        fontsize=fs,
                        fontname="helv",
                        color=wm_rgb,
                        fill_opacity=wm_op,
                        morph=(fitz.Point(cx, cy), fitz.Matrix(-45)),
                        overlay=True,
                    )
            doc.save(next_pdf, garbage=4, deflate=True)
            doc.close()
            cur_pdf = next_pdf
            steps_log.append(f"Marca d'água '{wm_text}' aplicada")

        # Etapa 5: Compressão Adaptativa v4.0
        if config.get("compress_enabled"):
            c_level = config.get("compress_level", "recommended")
            c_target_kb = float(config.get("compress_target_kb", 0) or 0)
            c_gray = bool(config.get("compress_grayscale", False))
            if progress_callback:
                progress_callback(70, "Executando Compressor Pro v4.0...")
            next_pdf = os.path.join(work_dir, "step_comp.pdf")
            st_c = compress_pdf_advanced(
                input_path=cur_pdf,
                output_path=next_pdf,
                gs_bin=gs_bin,
                level="target" if c_target_kb > 0 else c_level,
                grayscale=c_gray,
                strip_metadata=True,
                target_size_kb=c_target_kb,
            )
            cur_pdf = next_pdf
            steps_log.append(f"Compressão v4.0 ({st_c['engine']}): -{st_c['saved_percent']}%")

        # Etapa 6: Proteger com Senha AES-256
        pdf_pwd = (config.get("protect_password") or "").strip()
        if config.get("protect_enabled") and pdf_pwd:
            if progress_callback:
                progress_callback(86, "Aplicando criptografia AES-256 no PDF...")
            next_pdf = os.path.join(work_dir, "step_enc.pdf")
            if HAS_PIKEPDF:
                with pikepdf.open(cur_pdf) as pdf:
                    pdf.save(next_pdf, encryption=pikepdf.Encryption(user=pdf_pwd, owner=pdf_pwd, R=6))
            else:
                d_enc = fitz.open(cur_pdf)
                d_enc.save(next_pdf, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw=pdf_pwd, owner_pw=pdf_pwd)
                d_enc.close()
            cur_pdf = next_pdf
            steps_log.append("Criptografia AES-256 com senha aplicada")

        # Etapa 7: Empacotar em ZIP (opcional)
        out_name_base = (config.get("output_name") or f"{base_stem}_processado").strip()
        out_name_base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", out_name_base).strip(" ._") or f"{base_stem}_processado"
        if out_name_base.lower().endswith(".pdf") or out_name_base.lower().endswith(".zip"):
            out_name_base = os.path.splitext(out_name_base)[0]

        if config.get("wrap_zip_enabled"):
            if progress_callback:
                progress_callback(93, "Empacotando resultado final em arquivo .ZIP...")
            zip_out_dir = os.path.join(work_dir, "zip_out")
            os.makedirs(zip_out_dir, exist_ok=True)
            z_res = create_smart_zip_archive(
                files_data=[{"path": cur_pdf, "rel_path": f"{out_name_base}.pdf"}],
                output_dir=zip_out_dir,
                archive_name=out_name_base,
                algorithm="smart",
                precompress_pdfs=False,
                password=(config.get("zip_password") or "").strip(),
                gs_bin=gs_bin,
            )
            shutil.copy2(z_res["outputs"][0]["path"], output_path)
            final_filename = f"{out_name_base}.zip"
            steps_log.append(f"Empacotado em {final_filename}")
        else:
            shutil.copy2(cur_pdf, output_path)
            final_filename = f"{out_name_base}.pdf"

        final_size = os.path.getsize(output_path)
        saved_bytes = max(0, orig_total_size - final_size)
        saved_pct = round((saved_bytes / orig_total_size * 100), 1) if orig_total_size > 0 else 0

        return final_filename, steps_log, {
            "orig_size": orig_total_size,
            "final_size": final_size,
            "saved_bytes": saved_bytes,
            "saved_percent": saved_pct,
            "steps_executed": len(steps_log),
            "steps_log": steps_log,
            "is_zip": bool(config.get("wrap_zip_enabled")),
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ==============================================================================
# 4. INSPETOR & EDITOR DE METADADOS E PROPRIEDADES DO PDF
# ==============================================================================

def inspect_pdf_metadata(input_path):
    doc = None
    try:
        doc = fitz.open(input_path)
        meta = doc.metadata or {}
        fonts_set = set()
        widgets_count = 0
        signatures_count = 0
        for p in doc:
            for f in p.get_fonts(full=True):
                if len(f) > 3 and f[3]:
                    fonts_set.add(f[3])
            for w in (p.widgets() or []):
                widgets_count += 1
                if getattr(w, "field_type", None) == fitz.PDF_WIDGET_TYPE_SIGNATURE:
                    signatures_count += 1

        return {
            "file_size": os.path.getsize(input_path),
            "page_count": len(doc),
            "pdf_version": meta.get("format", "PDF"),
            "is_encrypted": bool(doc.is_encrypted),
            "embedded_files_count": doc.embfile_count(),
            "fonts_count": len(fonts_set),
            "fonts_sample": sorted(list(fonts_set))[:15],
            "form_fields_count": widgets_count,
            "signatures_count": signatures_count,
            "metadata": {
                "title": meta.get("title") or "",
                "author": meta.get("author") or "",
                "subject": meta.get("subject") or "",
                "keywords": meta.get("keywords") or "",
                "creator": meta.get("creator") or "",
                "producer": meta.get("producer") or "",
                "creationDate": meta.get("creationDate") or "",
                "modDate": meta.get("modDate") or "",
            },
        }
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


def update_pdf_metadata(input_path, output_path, fields=None, clear_all=False):
    doc = None
    try:
        doc = fitz.open(input_path)
        if clear_all:
            doc.set_metadata({})
            try:
                doc.scrub(metadata=True, xml_metadata=True, thumbnails=True, clean_pages=True)
                cat = doc.pdf_catalog()
                for key in ("PieceInfo", "SpiderInfo", "Metadata"):
                    doc.xref_set_key(cat, key, "null")
            except Exception:
                pass
        else:
            cur = dict(doc.metadata or {})
            for k in ("title", "author", "subject", "keywords", "creator", "producer"):
                if fields and k in fields:
                    cur[k] = str(fields[k] or "")
            doc.set_metadata(cur)

        doc.save(output_path, garbage=4, deflate=True)
        doc.close()
        doc = None
        return {"final_size": os.path.getsize(output_path), "cleared": bool(clear_all)}
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
