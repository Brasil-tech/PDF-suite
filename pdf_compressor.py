"""
Motor Avançado de Compressão Adaptativa de PDF — PDF Suite Pro v4.0 (100% Offline)

Combina múltiplas estratégias open-source em torneio real de tamanho em disco:
  1. Análise prévia (Raio-X do PDF): mede peso de imagens, fontes, vetores e duplicatas.
  2. Reamostragem inteligente por DPI efetivo real de exibição na página (`get_image_rects`).
  3. Deduplicação de imagens idênticas por hash SHA-256 + `garbage=4`.
  4. Preservação real de canal alfa (`/SMask`) e detecção de transparências falsas (100% opacas).
  5. Competição de codecs por imagem: JPEG Progressivo 4:2:0 vs PNG Paletizado 8-bit vs Modo Scan P&B.
  6. Limpeza estrutural profunda (`/PieceInfo`, XMP, thumbnails, subset de fontes).
  7. Passagem estrutural QPDF / pikepdf (Object Streams + Recompress Flate + controle de Linearização).
  8. Passagem Ghostscript com DPI/JPEGQ calibrados + reempacotamento QPDF.
  9. Modo Tamanho Alvo (Target Size em KB/MB) via busca binária automática de qualidade/DPI.
 10. Fallback seletivo para páginas com excesso extremo de vetores (CAD/mapas/gráficos pesados).
"""

import hashlib
import io
import math
import os
import shutil
import subprocess
import tempfile

import fitz  # PyMuPDF
from PIL import Image, ImageOps

try:
    import pikepdf
    HAS_PIKEPDF = True
except ImportError:
    pikepdf = None
    HAS_PIKEPDF = False

LANCZOS_FILTER = getattr(Image, "Resampling", Image).LANCZOS
QUANTIZE_FASTOCTREE = getattr(getattr(Image, "Quantize", None), "FASTOCTREE", 2)


# Perfis calibrados de compressão
PRESET_PROFILES = {
    "lossless": {
        "label": "Sem Perda (Lossless)",
        "dpi": 0,
        "quality": 100,
        "max_dimension": 0,
        "min_image_bytes": 0,
        "quantize_png": False,
        "strip_structure": False,
        "allow_gs": False,
        "allow_selective_raster": False,
    },
    "low": {
        "label": "Alta Qualidade (Impressão)",
        "dpi": 220,
        "quality": 84,
        "max_dimension": 2400,
        "min_image_bytes": 16384,
        "quantize_png": False,
        "strip_structure": False,
        "allow_gs": True,
        "allow_selective_raster": False,
    },
    "recommended": {
        "label": "Recomendada (Inteligente)",
        "dpi": 150,
        "quality": 68,
        "max_dimension": 1600,
        "min_image_bytes": 8192,
        "quantize_png": True,
        "strip_structure": False,
        "allow_gs": True,
        "allow_selective_raster": False,
    },
    "extreme": {
        "label": "Extrema (Máxima Redução)",
        "dpi": 96,
        "quality": 46,
        "max_dimension": 1100,
        "min_image_bytes": 3072,
        "quantize_png": True,
        "strip_structure": True,
        "allow_gs": True,
        "allow_selective_raster": True,
    },
}


def _safe_remove(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _make_temp_pdf():
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    return path


def _verify_pdf_integrity(path, expected_pages):
    """Garante que o arquivo candidato abre sem corrupção e mantém a contagem exata de páginas."""
    if not path or not os.path.exists(path):
        return False
    size = os.path.getsize(path)
    if size <= 0:
        return False
    doc = None
    try:
        doc = fitz.open(path)
        return len(doc) == expected_pages
    except Exception:
        return False
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


# ==============================================================================
# 1. RAIO-X PRÉVIO DO PDF (Análise de Composição e Recomendação Inteligente)
# ==============================================================================

def analyze_pdf(input_path):
    """
    Inspeciona o PDF em milissegundos para mostrar ao usuário exatamente onde está o peso:
    imagens (e duplicatas), fontes, streams vetoriais e estrutura/metadados.
    """
    doc = None
    try:
        file_size = os.path.getsize(input_path)
        doc = fitz.open(input_path)
        total_pages = len(doc)
        is_encrypted = bool(doc.is_encrypted)

        image_bytes_total = 0
        seen_img_xrefs = set()
        img_hashes = {}
        duplicate_images = 0
        total_image_refs = 0
        max_effective_dpi = 0
        pages_mostly_image = 0
        content_stream_bytes = 0
        font_xrefs = set()

        for p_idx in range(total_pages):
            page = doc[p_idx]
            page_area = max(1.0, page.rect.width * page.rect.height)

            try:
                content_stream_bytes += len(page.read_contents())
            except Exception:
                pass

            for f_info in page.get_fonts(full=True):
                font_xrefs.add(f_info[0])

            imgs = page.get_images(full=True)
            total_image_refs += len(imgs)

            covered_area = 0.0
            for img_info in imgs:
                xref = img_info[0]
                rects = page.get_image_rects(xref)
                for r in rects:
                    covered_area += max(0.0, r.width * r.height)

                if xref not in seen_img_xrefs:
                    seen_img_xrefs.add(xref)
                    try:
                        info = doc.extract_image(xref)
                        if info and info.get("image"):
                            raw = info["image"]
                            image_bytes_total += len(raw)
                            h = hashlib.sha256(raw).hexdigest()
                            if h in img_hashes:
                                duplicate_images += 1
                            else:
                                img_hashes[h] = xref

                            w_px = info.get("width", 0)
                            h_px = info.get("height", 0)
                            if rects and w_px > 0 and h_px > 0:
                                max_w_in = max(r.width for r in rects) / 72.0
                                max_h_in = max(r.height for r in rects) / 72.0
                                if max_w_in > 0.1 and max_h_in > 0.1:
                                    eff_dpi = int(max(w_px / max_w_in, h_px / max_h_in))
                                    if eff_dpi < 4000:
                                        max_effective_dpi = max(max_effective_dpi, eff_dpi)
                    except Exception:
                        pass

            # Heurística de página escaneada: imagem cobre >70% da folha e quase sem texto nativo
            if covered_area / page_area >= 0.70:
                try:
                    if len(page.get_text("text").strip()) < 80:
                        pages_mostly_image += 1
                except Exception:
                    pass

        # Estima peso real de fontes embutidas
        font_bytes_total = 0
        for fx in font_xrefs:
            try:
                buf = doc.extract_font(fx)[3]
                if buf:
                    font_bytes_total += len(buf)
            except Exception:
                pass

        # Normaliza percentuais para barra visual no frontend
        est_images = min(file_size, image_bytes_total)
        est_fonts = min(max(0, file_size - est_images), font_bytes_total)
        est_vectors = min(max(0, file_size - est_images - est_fonts), content_stream_bytes)
        est_other = max(0, file_size - est_images - est_fonts - est_vectors)

        img_pct = round((est_images / file_size) * 100, 1) if file_size > 0 else 0
        font_pct = round((est_fonts / file_size) * 100, 1) if file_size > 0 else 0
        vec_pct = round((est_vectors / file_size) * 100, 1) if file_size > 0 else 0
        other_pct = round(max(0.0, 100.0 - img_pct - font_pct - vec_pct), 1)

        is_scanned = total_pages > 0 and (pages_mostly_image / total_pages) >= 0.5

        # Recomendação automática personalizada
        if is_scanned:
            rec_preset = "recommended"
            rec_reason = (
                f"Documento escaneado detectado ({pages_mostly_image}/{total_pages} páginas em imagem). "
                "Recomendado ou Modo Scan P&B pode reduzir 65% a 90% mantendo ótima leitura."
            )
        elif img_pct >= 55:
            rec_preset = "recommended"
            extra_dup = f" e {duplicate_images} imagem(ns) duplicada(s)" if duplicate_images > 0 else ""
            dpi_msg = f" com até {max_effective_dpi} DPI efetivos" if max_effective_dpi > 180 else ""
            rec_reason = (
                f"Imagens representam {img_pct}% do arquivo{dpi_msg}{extra_dup}. "
                "O modo Recomendado reduz drasticamente o peso preservando todo o texto vetorial."
            )
        elif img_pct <= 10 and vec_pct >= 45:
            rec_preset = "lossless"
            rec_reason = (
                f"PDF predominantemente vetorial/texto ({vec_pct}%). "
                "O modo Sem Perda (Lossless) otimiza fontes e Object Streams sem perda visual."
            )
        else:
            rec_preset = "recommended"
            rec_reason = (
                "Composição mista equilibrada. O modo Recomendado otimiza imagens, fontes e estrutura QPDF."
            )

        return {
            "file_size": file_size,
            "total_pages": total_pages,
            "is_encrypted": is_encrypted,
            "is_scanned_likely": is_scanned,
            "scanned_pages": pages_mostly_image,
            "unique_images": len(seen_img_xrefs),
            "total_image_refs": total_image_refs,
            "duplicate_images": duplicate_images,
            "fonts_count": len(font_xrefs),
            "max_effective_dpi": max_effective_dpi,
            "breakdown": {
                "images_bytes": est_images,
                "images_pct": img_pct,
                "fonts_bytes": est_fonts,
                "fonts_pct": font_pct,
                "vectors_bytes": est_vectors,
                "vectors_pct": vec_pct,
                "other_bytes": est_other,
                "other_pct": other_pct,
            },
            "recommended_preset": rec_preset,
            "recommendation": rec_reason,
        }
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


# ==============================================================================
# 2. OTIMIZADOR DE IMAGENS POR DPI EFETIVO + SMASK REAL + DEDUPLICAÇÃO + CODECS
# ==============================================================================

def _collect_image_display_geometry(doc):
    """
    Varre todas as páginas para mapear, para cada xref de imagem:
      - a maior dimensão física (em polegadas) em que a imagem é exibida;
      - a primeira página onde aparece (necessária para chamar `page.replace_image`);
      - seu eventual xref de máscara alfa (`/SMask`).
    """
    geometry = {}  # xref -> {"max_w_in": float, "max_h_in": float, "page_idx": int, "smask": int}

    for p_idx in range(len(doc)):
        page = doc[p_idx]
        for img_info in page.get_images(full=True):
            xref = img_info[0]
            smask = img_info[1] if len(img_info) > 1 else 0
            rects = page.get_image_rects(xref)

            max_w_in = 0.0
            max_h_in = 0.0
            for r in rects:
                max_w_in = max(max_w_in, abs(r.width) / 72.0)
                max_h_in = max(max_h_in, abs(r.height) / 72.0)

            if xref not in geometry:
                geometry[xref] = {
                    "max_w_in": max_w_in,
                    "max_h_in": max_h_in,
                    "page_idx": p_idx,
                    "smask": smask,
                }
            else:
                g = geometry[xref]
                g["max_w_in"] = max(g["max_w_in"], max_w_in)
                g["max_h_in"] = max(g["max_h_in"], max_h_in)
                if smask and not g["smask"]:
                    g["smask"] = smask

    return geometry


def _encode_best_opaque(img, quality, grayscale=False, bw_mode=False, quantize_png=True):
    """
    Compete entre codecs otimizados para imagem opaca e retorna o menor fluxo de bytes:
      - Modo Scan P&B (`bw_mode`): compara 1-bit PNG (alto contraste) vs JPEG Grayscale progressivo.
      - Modo Colorido/Cinza: compara JPEG Progressivo 4:2:0 vs PNG Paletizado (para gráficos/telas/logos).
    """
    candidates = []

    if bw_mode:
        gray = img.convert("L")
        gray = ImageOps.autocontrast(gray, cutoff=2)

        # Candidato 1: Binarizado 1-bit limpo (excelente para texto escaneado / boletos / notas fiscais)
        bw = gray.point(lambda x: 0 if x < 178 else 255, mode="1")
        buf_bw = io.BytesIO()
        bw.save(buf_bw, format="PNG", optimize=True)
        candidates.append(buf_bw.getvalue())

        # Candidato 2: JPEG Grayscale progressivo com qualidade calibrada
        buf_gjpg = io.BytesIO()
        gray.save(buf_gjpg, format="JPEG", quality=max(32, min(quality, 68)), optimize=True, progressive=True)
        candidates.append(buf_gjpg.getvalue())
        return min(candidates, key=len)

    if grayscale:
        work = img.convert("L")
        buf_jpg = io.BytesIO()
        work.save(buf_jpg, format="JPEG", quality=quality, optimize=True, progressive=True)
        candidates.append(buf_jpg.getvalue())

        # Para gráficos simples em tons de cinza (ex.: tabelas/screenshots), PNG quantizado pode vencer JPEG
        if quantize_png and work.width * work.height <= 2_500_000:
            try:
                p_img = work.quantize(colors=64, method=QUANTIZE_FASTOCTREE)
                buf_png = io.BytesIO()
                p_img.save(buf_png, format="PNG", optimize=True)
                candidates.append(buf_png.getvalue())
            except Exception:
                pass
        return min(candidates, key=len)

    # Imagem colorida opaca
    rgb = img.convert("RGB") if img.mode != "RGB" else img
    buf_jpg = io.BytesIO()
    rgb.save(
        buf_jpg,
        format="JPEG",
        quality=quality,
        optimize=True,
        progressive=True,
        subsampling="4:2:0",
    )
    candidates.append(buf_jpg.getvalue())

    # Heurística rápida: gráficos/capturas de tela de tamanho moderado com poucas cores comprimem melhor em PNG paletizado
    if quantize_png and rgb.width * rgb.height <= 1_800_000:
        try:
            sample = rgb.resize((min(128, rgb.width), min(128, rgb.height)))
            colors = sample.getcolors(maxcolors=96)
            if colors is not None:
                pal = rgb.quantize(colors=min(128, max(16, len(colors) * 2)), method=QUANTIZE_FASTOCTREE)
                buf_png = io.BytesIO()
                pal.save(buf_png, format="PNG", optimize=True)
                candidates.append(buf_png.getvalue())
        except Exception:
            pass

    return min(candidates, key=len)


def _encode_best_transparent(rgba_img, grayscale=False, bw_mode=False, quantize_png=True):
    """Otimiza imagem com transparência real preservando o canal alfa."""
    work = rgba_img.convert("RGBA")
    if grayscale or bw_mode:
        l_chan = work.convert("L")
        if bw_mode:
            l_chan = ImageOps.autocontrast(l_chan, cutoff=2)
        a_chan = work.split()[3]
        work = Image.merge("RGBA", (l_chan, l_chan, l_chan, a_chan))

    candidates = []
    buf_std = io.BytesIO()
    work.save(buf_std, format="PNG", optimize=True)
    candidates.append(buf_std.getvalue())

    if quantize_png:
        try:
            q_img = work.quantize(colors=256, method=QUANTIZE_FASTOCTREE)
            buf_q = io.BytesIO()
            q_img.save(buf_q, format="PNG", optimize=True)
            candidates.append(buf_q.getvalue())
        except Exception:
            pass

    return min(candidates, key=len)


def optimize_images_pro(
    doc,
    target_dpi=150,
    quality=68,
    max_dimension=1600,
    grayscale=False,
    bw_mode=False,
    min_image_bytes=8192,
    quantize_png=True,
    progress_callback=None,
    stats=None,
):
    """
    Reamostragem por DPI efetivo real, reconstrução segura de `/SMask`,
    deduplicação por SHA-256 e competição de codecs por imagem.
    """
    geometry = _collect_image_display_geometry(doc)
    total_imgs = len(geometry)
    if total_imgs == 0:
        return

    hash_cache = {}  # content_hash -> {"bytes": bytes, "orig_bytes": int}
    items = list(geometry.items())

    for idx, (xref, geo) in enumerate(items):
        if progress_callback and (idx % 3 == 0 or idx == total_imgs - 1):
            pct = 8 + int(((idx + 1) / total_imgs) * 58)
            progress_callback(pct, f"Otimizando imagem {idx + 1}/{total_imgs} (DPI efetivo & codecs)...")

        try:
            img_dict = doc.extract_image(xref)
            if not img_dict or not img_dict.get("image"):
                continue

            raw_bytes = img_dict["image"]
            smask_xref = geo.get("smask", 0)
            smask_raw = b""
            if smask_xref and smask_xref > 0:
                try:
                    sm_dict = doc.extract_image(smask_xref)
                    if sm_dict and sm_dict.get("image"):
                        smask_raw = sm_dict["image"]
                except Exception:
                    smask_raw = b""

            orig_total_bytes = len(raw_bytes) + len(smask_raw)
            force_color_change = grayscale or bw_mode

            # Ignora micro-ícones já minúsculos quando não houver mudança de cor forçada
            if not force_color_change and orig_total_bytes < min_image_bytes:
                if stats is not None:
                    stats["skipped"] += 1
                continue

            # Calcula dimensão alvo baseada no DPI efetivo real de exibição na página
            img = Image.open(io.BytesIO(raw_bytes))
            width, height = img.size
            if width <= 4 or height <= 4:
                continue

            target_w, target_h = width, height
            max_w_in = geo.get("max_w_in", 0.0)
            max_h_in = geo.get("max_h_in", 0.0)

            if target_dpi > 0 and max_w_in > 0.05 and max_h_in > 0.05:
                dpi_w = int(math.ceil(max_w_in * target_dpi))
                dpi_h = int(math.ceil(max_h_in * target_dpi))
                # Só reduz (nunca amplia/upscale!) e mantém piso seguro contra borrão em mini-logos
                if width > dpi_w or height > dpi_h:
                    scale = min(dpi_w / width, dpi_h / height)
                    new_w = max(24, int(round(width * scale)))
                    new_h = max(24, int(round(height * scale)))
                    if new_w < width or new_h < height:
                        target_w, target_h = new_w, new_h

            # Teto de segurança por max_dimension
            if max_dimension > 0 and (target_w > max_dimension or target_h > max_dimension):
                cap_ratio = min(max_dimension / target_w, max_dimension / target_h)
                target_w = max(24, int(round(target_w * cap_ratio)))
                target_h = max(24, int(round(target_h * cap_ratio)))

            # Chave de deduplicação: conteúdo + smask + dimensão alvo + flags
            h = hashlib.sha256(raw_bytes)
            if smask_raw:
                h.update(b"|SM|")
                h.update(smask_raw)
            cache_key = f"{h.hexdigest()}:{target_w}x{target_h}:{quality}:{int(grayscale)}:{int(bw_mode)}"

            if cache_key in hash_cache:
                cached_bytes = hash_cache[cache_key]
                if cached_bytes is not None:
                    doc[geo["page_idx"]].replace_image(xref, stream=cached_bytes)
                    if stats is not None:
                        stats["deduplicated"] += 1
                        stats["optimized"] += 1
                else:
                    if stats is not None:
                        stats["skipped"] += 1
                continue

            # Detecta e reconstrói transparência real (tanto embutida quanto via /SMask do PDF)
            has_real_alpha = False
            work_img = img

            if smask_raw:
                try:
                    alpha_img = Image.open(io.BytesIO(smask_raw)).convert("L")
                    lo_a, _hi_a = alpha_img.getextrema()
                    if lo_a < 252:
                        has_real_alpha = True
                        base_rgb = img.convert("RGB")
                        if alpha_img.size != base_rgb.size:
                            alpha_img = alpha_img.resize(base_rgb.size, resample=LANCZOS_FILTER)
                        work_img = base_rgb.copy()
                        work_img.putalpha(alpha_img)
                    else:
                        # Máscara alfa era 100% opaca! Descartar SMask gera enorme ganho de tamanho.
                        has_real_alpha = False
                        work_img = img.convert("RGB")
                except Exception:
                    # Se não for possível reconstruir SMask com segurança, pula para não corromper transparência
                    hash_cache[cache_key] = None
                    if stats is not None:
                        stats["skipped"] += 1
                    continue
            elif img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba_check = img.convert("RGBA")
                lo_a, _hi_a = rgba_check.split()[3].getextrema()
                if lo_a < 252:
                    has_real_alpha = True
                    work_img = rgba_check
                else:
                    has_real_alpha = False
                    work_img = rgba_check.convert("RGB")

            # Redimensionamento de alta nitidez (Lanczos)
            if target_w < work_img.width or target_h < work_img.height:
                work_img = work_img.resize((target_w, target_h), resample=LANCZOS_FILTER)

            # Competição de codecs
            if has_real_alpha:
                new_bytes = _encode_best_transparent(
                    work_img,
                    grayscale=grayscale,
                    bw_mode=bw_mode,
                    quantize_png=quantize_png,
                )
            else:
                new_bytes = _encode_best_opaque(
                    work_img,
                    quality=quality,
                    grayscale=grayscale,
                    bw_mode=bw_mode,
                    quantize_png=quantize_png,
                )

            if len(new_bytes) < orig_total_bytes or force_color_change:
                doc[geo["page_idx"]].replace_image(xref, stream=new_bytes)
                hash_cache[cache_key] = new_bytes
                if stats is not None:
                    stats["optimized"] += 1
            else:
                hash_cache[cache_key] = None
                if stats is not None:
                    stats["skipped"] += 1

        except Exception as e:
            print(f"[WARN] Erro ao otimizar imagem xref {xref}: {e}")
            if stats is not None:
                stats["errors"] += 1


# ==============================================================================
# 3. LIMPEZA ESTRUTURAL (PyMuPDF + pikepdf/QPDF + Ghostscript)
# ==============================================================================

def _save_mupdf_compact(doc, dst_path, strip_metadata=True, strip_structure=False):
    if strip_metadata:
        try:
            doc.scrub(
                metadata=True,
                xml_metadata=True,
                thumbnails=True,
                attached_files=False,
                embedded_files=False,
                clean_pages=True,
            )
        except Exception as e:
            print(f"[WARN] scrub parcial: {e}")

    try:
        doc.subset_fonts()
    except Exception as e:
        print(f"[WARN] subset_fonts ignorado: {e}")

    # Limpa chaves proprietárias pesadas no catálogo (Adobe PieceInfo, SpiderInfo)
    if strip_metadata:
        try:
            cat_xref = doc.pdf_catalog()
            for key in ("PieceInfo", "SpiderInfo", "Metadata"):
                doc.xref_set_key(cat_xref, key, "null")
            if strip_structure:
                doc.xref_set_key(cat_xref, "StructTreeRoot", "null")
        except Exception:
            pass

    save_kwargs = {
        "garbage": 4,
        "deflate": True,
        "deflate_images": True,
        "deflate_fonts": True,
        "clean": True,
    }
    try:
        doc.save(dst_path, use_objstms=1, **save_kwargs)
    except TypeError:
        doc.save(dst_path, **save_kwargs)


def optimize_with_pikepdf_pro(src_path, dst_path, strip_metadata=True, linearize=False):
    """
    Otimização estrutural profunda via QPDF (pikepdf):
      - Remove recursos não referenciados e dados privados `/PieceInfo` / `/Thumb`;
      - Recomprime todos os streams Flate com nível máximo;
      - Empacota objetos em Object Streams (exceto quando linearize=True exigir compatibilidade).
    """
    if not HAS_PIKEPDF:
        shutil.copy2(src_path, dst_path)
        return False

    with pikepdf.open(src_path) as pdf:
        if strip_metadata:
            try:
                for key in ("/PieceInfo", "/SpiderInfo", "/Metadata"):
                    if key in pdf.Root:
                        del pdf.Root[key]
                with pdf.open_metadata() as meta:
                    meta.clear()
            except Exception:
                pass

            for page in pdf.pages:
                for key in ("/PieceInfo", "/Thumb"):
                    try:
                        if key in page.obj:
                            del page.obj[key]
                    except Exception:
                        pass

        pdf.remove_unreferenced_resources()

        save_opts = {
            "compress_streams": True,
            "recompress_flate": True,
            "object_stream_mode": pikepdf.ObjectStreamMode.generate,
            "linearize": bool(linearize),
        }
        try:
            pdf.save(dst_path, **save_opts)
        except Exception:
            # Fallback seguro caso alguma versão do QPDF rejeite linearize + object streams juntos
            save_opts["linearize"] = False
            pdf.save(dst_path, **save_opts)
    return True


def compress_with_ghostscript_pro(
    gs_bin,
    input_path,
    output_path,
    target_dpi=150,
    quality=68,
    grayscale=False,
    bw_mode=False,
):
    """
    Passagem Ghostscript com parâmetros precisos de DPI, qualidade JPEG e CompatibilityLevel 1.5.
    """
    dpi = max(72, min(300, int(target_dpi or 150)))
    mono_dpi = min(300, max(150, dpi * 2))
    jpeg_q = max(25, min(95, int(quality or 68)))

    if dpi <= 100:
        preset = "/screen"
    elif dpi <= 170:
        preset = "/ebook"
    else:
        preset = "/printer"

    cmd = [
        gs_bin,
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.5",
        f"-dPDFSETTINGS={preset}",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        "-dSubsetFonts=true",
        "-dDownsampleColorImages=true",
        "-dColorImageDownsampleType=/Bicubic",
        f"-dColorImageResolution={dpi}",
        "-dColorImageDownsampleThreshold=1.1",
        "-dDownsampleGrayImages=true",
        "-dGrayImageDownsampleType=/Bicubic",
        f"-dGrayImageResolution={dpi}",
        "-dGrayImageDownsampleThreshold=1.1",
        "-dDownsampleMonoImages=true",
        "-dMonoImageDownsampleType=/Subsample",
        f"-dMonoImageResolution={mono_dpi}",
        "-dAutoFilterColorImages=false",
        "-dColorImageFilter=/DCTEncode",
        "-dAutoFilterGrayImages=false",
        "-dGrayImageFilter=/DCTEncode",
        f"-dJPEGQ={jpeg_q}",
    ]
    if grayscale or bw_mode:
        cmd.extend([
            "-sColorConversionStrategy=Gray",
            "-dProcessColorModel=/DeviceGray",
        ])
    cmd.extend([f"-sOutputFile={output_path}", input_path])
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)


def build_selective_raster_candidate(
    input_path,
    output_path,
    dpi=110,
    quality=55,
    grayscale=False,
    bw_mode=False,
    vector_threshold_bytes=180_000,
    force_all_pages=False,
):
    """
    Rasteriza seletivamente APENAS páginas com excesso extremo de vetores (ex.: mapas CAD,
    gráficos com 50.000 nós), preservando texto vetorial selecionável nas demais páginas!
    Se `force_all_pages=True` (usado como último recurso para atingir uma meta de tamanho rígida),
    rasteriza todas as páginas de forma controlada.
    """
    src = None
    out = None
    rasterized_pages = 0
    try:
        src = fitz.open(input_path)
        out = fitz.open()

        for p_idx in range(len(src)):
            page = src[p_idx]
            try:
                stream_len = len(page.read_contents())
            except Exception:
                stream_len = 0

            if force_all_pages or stream_len >= vector_threshold_bytes:
                pix = page.get_pixmap(dpi=dpi, alpha=False)
                pil_img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                img_bytes = _encode_best_opaque(
                    pil_img,
                    quality=quality,
                    grayscale=grayscale,
                    bw_mode=bw_mode,
                    quantize_png=False,
                )
                new_p = out.new_page(width=page.rect.width, height=page.rect.height)
                new_p.insert_image(new_p.rect, stream=img_bytes)
                rasterized_pages += 1
            else:
                out.insert_pdf(src, from_page=p_idx, to_page=p_idx)

        if rasterized_pages == 0:
            return False, 0

        _save_mupdf_compact(out, output_path, strip_metadata=True, strip_structure=True)
        return True, rasterized_pages
    finally:
        if out is not None:
            try:
                out.close()
            except Exception:
                pass
        if src is not None:
            try:
                src.close()
            except Exception:
                pass


# ==============================================================================
# 4. PIPELINE DE EXECUÇÃO ÚNICA (TORNEIO MULTI-MOTOR)
# ==============================================================================

def _run_single_pass(
    input_path,
    total_pages,
    gs_bin=None,
    level="recommended",
    dpi=150,
    quality=68,
    max_dimension=1600,
    min_image_bytes=8192,
    grayscale=False,
    bw_mode=False,
    strip_metadata=True,
    strip_structure=False,
    quantize_png=True,
    linearize=False,
    allow_gs=True,
    allow_selective_raster=False,
    force_raster_all=False,
    progress_callback=None,
):
    """
    Executa um passe completo de compressão comparando candidatos reais em disco:
      A) PyMuPDF (DPI efetivo + SMask + dedup + codecs + scrub + subset_fonts)
      B) PyMuPDF -> pikepdf/QPDF (Object Streams + Flate recompress)
      C) Ghostscript (DPI + JPEGQ) -> pikepdf/QPDF (se instalado e habilitado)
      D) Rasterização seletiva de páginas vetoriais pesadas (quando aplicável)
    Retorna `(best_path, engine_label, stats, cleanup_list)`.
    """
    temp_files = []
    stats = {"optimized": 0, "deduplicated": 0, "skipped": 0, "errors": 0, "rasterized_pages": 0}
    candidates = []  # list of (size, path, label)

    def _register(path, label):
        if _verify_pdf_integrity(path, total_pages):
            candidates.append((os.path.getsize(path), path, label))

    # --- Candidato A: PyMuPDF ---
    doc = None
    mupdf_path = _make_temp_pdf()
    temp_files.append(mupdf_path)
    try:
        doc = fitz.open(input_path)
        if level != "lossless":
            optimize_images_pro(
                doc,
                target_dpi=dpi,
                quality=quality,
                max_dimension=max_dimension,
                grayscale=grayscale,
                bw_mode=bw_mode,
                min_image_bytes=min_image_bytes,
                quantize_png=quantize_png,
                progress_callback=progress_callback,
                stats=stats,
            )
        elif progress_callback:
            progress_callback(45, "Aplicando otimização estrutural sem perda (fontes e streams)...")

        if progress_callback:
            progress_callback(72, "Removendo metadados privados e fazendo subset de fontes...")

        _save_mupdf_compact(doc, mupdf_path, strip_metadata=strip_metadata, strip_structure=strip_structure)
        doc.close()
        doc = None
        _register(mupdf_path, "PyMuPDF Pro")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass

    # --- Candidato B: PyMuPDF -> pikepdf / QPDF ---
    if HAS_PIKEPDF and os.path.exists(mupdf_path) and os.path.getsize(mupdf_path) > 0:
        if progress_callback:
            progress_callback(82, "Compactando Object Streams e fluxos Flate com pikepdf (QPDF)...")
        pike_path = _make_temp_pdf()
        temp_files.append(pike_path)
        try:
            optimize_with_pikepdf_pro(
                mupdf_path,
                pike_path,
                strip_metadata=strip_metadata,
                linearize=linearize,
            )
            _register(pike_path, "PyMuPDF Pro + pikepdf/QPDF")
        except Exception as e:
            print(f"[WARN] pikepdf sobre PyMuPDF falhou: {e}")

    # Em modo Lossless, também testa pikepdf direto sobre o original (às vezes PyMuPDF reescreve fontes maiores)
    if level == "lossless" and HAS_PIKEPDF:
        pike_direct = _make_temp_pdf()
        temp_files.append(pike_direct)
        try:
            optimize_with_pikepdf_pro(
                input_path,
                pike_direct,
                strip_metadata=strip_metadata,
                linearize=linearize,
            )
            _register(pike_direct, "pikepdf/QPDF Lossless")
        except Exception as e:
            print(f"[WARN] pikepdf direto falhou: {e}")

    # --- Candidato C: Ghostscript -> pikepdf/QPDF (se instalado e não-lossless) ---
    if gs_bin and allow_gs and level != "lossless":
        if progress_callback:
            progress_callback(89, "Executando motor Ghostscript (pdfwrite) para comparação...")
        gs_path = _make_temp_pdf()
        temp_files.append(gs_path)
        try:
            compress_with_ghostscript_pro(
                gs_bin,
                input_path,
                gs_path,
                target_dpi=dpi,
                quality=quality,
                grayscale=grayscale,
                bw_mode=bw_mode,
            )
            _register(gs_path, "Ghostscript")

            # Encadeia QPDF em cima do Ghostscript para espremer mais 5-15%!
            if HAS_PIKEPDF and _verify_pdf_integrity(gs_path, total_pages):
                gs_pike = _make_temp_pdf()
                temp_files.append(gs_pike)
                try:
                    optimize_with_pikepdf_pro(gs_path, gs_pike, strip_metadata=strip_metadata, linearize=linearize)
                    _register(gs_pike, "Ghostscript + pikepdf/QPDF")
                except Exception:
                    pass
        except Exception as e:
            print(f"[WARN] Ghostscript falhou (mantendo PyMuPDF+QPDF): {e}")

    # --- Candidato D: Rasterização seletiva de páginas vetoriais gigantes ---
    orig_size = os.path.getsize(input_path)
    best_so_far = min((c[0] for c in candidates), default=orig_size)
    low_savings = orig_size > 350_000 and best_so_far > orig_size * 0.88

    if (allow_selective_raster and low_savings) or force_raster_all:
        if progress_callback:
            progress_callback(94, "Compactando páginas de alta densidade vetorial...")
        raster_path = _make_temp_pdf()
        temp_files.append(raster_path)
        try:
            ok, r_pages = build_selective_raster_candidate(
                input_path,
                raster_path,
                dpi=max(72, min(dpi or 110, 140)),
                quality=max(32, min(quality or 55, 68)),
                grayscale=grayscale,
                bw_mode=bw_mode,
                force_all_pages=force_raster_all,
            )
            if ok:
                stats["rasterized_pages"] = r_pages
                if HAS_PIKEPDF:
                    rp_pike = _make_temp_pdf()
                    temp_files.append(rp_pike)
                    try:
                        optimize_with_pikepdf_pro(raster_path, rp_pike, strip_metadata=True, linearize=linearize)
                        _register(rp_pike, f"Híbrido Vetor/Raster + QPDF ({r_pages} pág.)")
                    except Exception:
                        _register(raster_path, f"Híbrido Vetor/Raster ({r_pages} pág.)")
                else:
                    _register(raster_path, f"Híbrido Vetor/Raster ({r_pages} pág.)")
        except Exception as e:
            print(f"[WARN] Candidato raster seletivo falhou: {e}")

    if not candidates:
        return input_path, "Original mantido", stats, temp_files

    candidates.sort(key=lambda item: item[0])
    _, best_path, best_label = candidates[0]
    return best_path, best_label, stats, temp_files


# ==============================================================================
# 5. MOTOR PRINCIPAL + BUSCA BINÁRIA PARA TAMANHO ALVO (TARGET SIZE)
# ==============================================================================

def compress_pdf_advanced(
    input_path,
    output_path,
    gs_bin=None,
    level="recommended",
    dpi=150,
    quality=68,
    max_dimension=1600,
    grayscale=False,
    bw_mode=False,
    strip_metadata=True,
    linearize=False,
    target_size_kb=0,
    allow_target_grayscale=True,
    progress_callback=None,
):
    """
    Ponto de entrada principal do compressor avançado.
    Escreve o resultado vencedor em `output_path` e retorna um dicionário completo de métricas.
    """
    orig_size = os.path.getsize(input_path)
    doc_probe = fitz.open(input_path)
    total_pages = len(doc_probe)
    doc_probe.close()

    if total_pages == 0:
        raise ValueError("O arquivo PDF enviado não possui páginas.")

    all_temps = []
    try:
        # ------------------------------------------------------------------
        # MODO ESPECIAL: TAMANHO ALVO (Busca Binária Automática de Qualidade)
        # ------------------------------------------------------------------
        if level == "target" and target_size_kb and target_size_kb > 0:
            target_bytes = int(target_size_kb * 1024)
            target_reached = False
            chosen_path = input_path
            chosen_engine = "Já abaixo do limite alvo"
            chosen_stats = {"optimized": 0, "deduplicated": 0, "skipped": 0, "errors": 0, "rasterized_pages": 0}
            applied_dpi = 0
            applied_quality = 100

            if orig_size <= target_bytes and not grayscale and not bw_mode:
                shutil.copy2(input_path, output_path)
                target_reached = True
            else:
                # Passo 1: Tenta Lossless primeiro (0 perda visual!)
                if not grayscale and not bw_mode:
                    if progress_callback:
                        progress_callback(12, "Meta de tamanho: testando otimização sem perda primeiro...")
                    p_loss, lbl_loss, st_loss, t_loss = _run_single_pass(
                        input_path,
                        total_pages,
                        gs_bin=gs_bin,
                        level="lossless",
                        strip_metadata=True,
                        linearize=linearize,
                    )
                    all_temps.extend(t_loss)
                    if os.path.getsize(p_loss) < os.path.getsize(chosen_path):
                        chosen_path, chosen_engine, chosen_stats = p_loss, lbl_loss, st_loss
                    if os.path.getsize(chosen_path) <= target_bytes:
                        target_reached = True

                # Passo 2: Escada calibrada de (DPI, Qualidade, max_dim) percorrida com Busca Binária
                if not target_reached:
                    ladder = [
                        (240, 86, 2600),
                        (200, 78, 2200),
                        (165, 70, 1800),
                        (140, 62, 1500),
                        (115, 52, 1250),
                        (96, 42, 1050),
                        (82, 34, 900),
                        (72, 26, 780),
                    ]
                    lo_idx, hi_idx = 0, len(ladder) - 1
                    best_valid = None  # (size, path, engine, stats, dpi, quality)
                    smallest_seen = (os.path.getsize(chosen_path), chosen_path, chosen_engine, chosen_stats, 0, 100)

                    step_num = 0
                    while lo_idx <= hi_idx:
                        step_num += 1
                        mid = (lo_idx + hi_idx) // 2
                        cur_dpi, cur_q, cur_dim = ladder[mid]
                        if progress_callback:
                            pct = min(82, 18 + step_num * 15)
                            progress_callback(
                                pct,
                                f"Busca inteligente de meta (passo {step_num}): testando {cur_dpi} DPI / qualidade {cur_q}%...",
                            )

                        cand_path, cand_lbl, cand_st, cand_temps = _run_single_pass(
                            input_path,
                            total_pages,
                            gs_bin=gs_bin,
                            level="custom",
                            dpi=cur_dpi,
                            quality=cur_q,
                            max_dimension=cur_dim,
                            min_image_bytes=3072,
                            grayscale=grayscale,
                            bw_mode=bw_mode,
                            strip_metadata=True,
                            strip_structure=(mid >= 5),
                            quantize_png=True,
                            linearize=linearize,
                            allow_gs=True,
                            allow_selective_raster=(mid >= 5),
                        )
                        all_temps.extend(cand_temps)
                        cand_size = os.path.getsize(cand_path)

                        if cand_size < smallest_seen[0]:
                            smallest_seen = (cand_size, cand_path, cand_lbl, cand_st, cur_dpi, cur_q)

                        if cand_size <= target_bytes:
                            # Cabe na meta! Tenta subir a qualidade (índice menor)
                            best_valid = (cand_size, cand_path, cand_lbl, cand_st, cur_dpi, cur_q)
                            hi_idx = mid - 1
                        else:
                            # Ainda grande demais — precisa comprimir mais (índice maior)
                            lo_idx = mid + 1

                    if best_valid is not None:
                        _, chosen_path, chosen_engine, chosen_stats, applied_dpi, applied_quality = best_valid
                        chosen_engine = f"{chosen_engine} (Meta {applied_dpi} DPI / Q{applied_quality})"
                        target_reached = True
                    else:
                        # Passo 3: Último recurso se ainda exceder a meta: Tons de Cinza + Rasterização controlada
                        if progress_callback:
                            progress_callback(88, "Aplicando otimização extrema para alcançar o tamanho alvo...")
                        use_gray = grayscale or bw_mode or allow_target_grayscale
                        for fb_dpi, fb_q in ((88, 38), (72, 26)):
                            fb_path, fb_lbl, fb_st, fb_temps = _run_single_pass(
                                input_path,
                                total_pages,
                                gs_bin=gs_bin,
                                level="extreme",
                                dpi=fb_dpi,
                                quality=fb_q,
                                max_dimension=850,
                                min_image_bytes=1024,
                                grayscale=use_gray,
                                bw_mode=bw_mode,
                                strip_metadata=True,
                                strip_structure=True,
                                quantize_png=True,
                                linearize=False,
                                allow_gs=True,
                                allow_selective_raster=True,
                                force_raster_all=True,
                            )
                            all_temps.extend(fb_temps)
                            fb_size = os.path.getsize(fb_path)
                            if fb_size < smallest_seen[0]:
                                smallest_seen = (fb_size, fb_path, fb_lbl, fb_st, fb_dpi, fb_q)
                            if fb_size <= target_bytes:
                                target_reached = True
                                break

                        _, chosen_path, chosen_engine, chosen_stats, applied_dpi, applied_quality = smallest_seen
                        chosen_engine = f"{chosen_engine} ({applied_dpi} DPI / Q{applied_quality})"

                if os.path.getsize(chosen_path) < orig_size or grayscale or bw_mode:
                    shutil.copy2(chosen_path, output_path)
                else:
                    shutil.copy2(input_path, output_path)

            final_size = os.path.getsize(output_path)
            saved_bytes = max(0, orig_size - final_size)
            saved_percent = round((saved_bytes / orig_size * 100), 1) if orig_size > 0 else 0
            return {
                "orig_size": orig_size,
                "final_size": final_size,
                "saved_bytes": saved_bytes,
                "saved_percent": saved_percent,
                "optimized_images": chosen_stats["optimized"],
                "deduplicated_images": chosen_stats["deduplicated"],
                "rasterized_pages": chosen_stats["rasterized_pages"],
                "total_pages": total_pages,
                "engine": chosen_engine,
                "applied_dpi": applied_dpi,
                "applied_quality": applied_quality,
                "target_size_kb": target_size_kb,
                "target_reached": final_size <= target_bytes,
            }

        # ------------------------------------------------------------------
        # MODOS PADRÃO E PERSONALIZADO (lossless / low / recommended / extreme / custom)
        # ------------------------------------------------------------------
        if level in PRESET_PROFILES:
            prof = PRESET_PROFILES[level]
            eff_dpi = prof["dpi"]
            eff_quality = prof["quality"]
            eff_max_dim = prof["max_dimension"]
            eff_min_bytes = prof["min_image_bytes"]
            eff_quantize = prof["quantize_png"]
            eff_strip_struct = prof["strip_structure"]
            eff_allow_gs = prof["allow_gs"]
            eff_selective_raster = prof["allow_selective_raster"]
        else:
            eff_dpi = max(72, min(300, int(dpi or 150)))
            eff_quality = max(20, min(95, int(quality or 68)))
            eff_max_dim = max(400, min(3500, int(max_dimension or 1600)))
            eff_min_bytes = 4096
            eff_quantize = True
            eff_strip_struct = False
            eff_allow_gs = True
            eff_selective_raster = False

        best_path, best_engine, stats, temps = _run_single_pass(
            input_path,
            total_pages,
            gs_bin=gs_bin,
            level=level,
            dpi=eff_dpi,
            quality=eff_quality,
            max_dimension=eff_max_dim,
            min_image_bytes=eff_min_bytes,
            grayscale=grayscale,
            bw_mode=bw_mode,
            strip_metadata=strip_metadata,
            strip_structure=eff_strip_struct,
            quantize_png=eff_quantize,
            linearize=linearize,
            allow_gs=eff_allow_gs,
            allow_selective_raster=eff_selective_raster,
            progress_callback=progress_callback,
        )
        all_temps.extend(temps)

        # Garante que nunca aumenta o arquivo (exceto quando o usuário pediu explicitamente Grayscale/P&B)
        force_transform = (grayscale or bw_mode) and level != "lossless"
        if force_transform or os.path.getsize(best_path) < orig_size:
            shutil.copy2(best_path, output_path)
        else:
            shutil.copy2(input_path, output_path)
            best_engine = f"{best_engine} (já otimizado)"

        final_size = os.path.getsize(output_path)
        saved_bytes = max(0, orig_size - final_size)
        saved_percent = round((saved_bytes / orig_size * 100), 1) if orig_size > 0 else 0

        return {
            "orig_size": orig_size,
            "final_size": final_size,
            "saved_bytes": saved_bytes,
            "saved_percent": saved_percent,
            "optimized_images": stats["optimized"],
            "deduplicated_images": stats["deduplicated"],
            "rasterized_pages": stats["rasterized_pages"],
            "total_pages": total_pages,
            "engine": best_engine,
            "applied_dpi": eff_dpi,
            "applied_quality": eff_quality,
            "target_size_kb": 0,
            "target_reached": True,
        }
    finally:
        for p in set(all_temps):
            if p != input_path and p != output_path:
                _safe_remove(p)
