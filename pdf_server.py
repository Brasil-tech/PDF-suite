import os
import sys
import re
import glob
import json
import base64
import shutil
import subprocess
import threading
import uuid
import time
import tempfile
import io
import zipfile
from datetime import datetime
from xml.sax.saxutils import escape as xml_escape
from concurrent.futures import ThreadPoolExecutor

import fitz  # PyMuPDF
from flask import Flask, request, send_file, jsonify, send_from_directory
from flask_cors import CORS
from PIL import Image
from xhtml2pdf import pisa
from pdf_compressor import analyze_pdf, compress_pdf_advanced
from zip_manager import (
    HAS_PYZIPPER,
    create_smart_zip_archive,
    extract_single_from_zip,
    inspect_zip_archive,
    merge_pdfs_inside_zip,
    reoptimize_existing_zip,
)
from pdf_enterprise import (
    apply_lgpd_redactions,
    compare_two_pdfs,
    inspect_pdf_metadata,
    run_automation_pipeline,
    scan_lgpd_sensitive_data,
    update_pdf_metadata,
)

try:
    import pikepdf
    HAS_PIKEPDF = True
except ImportError:
    pikepdf = None
    HAS_PIKEPDF = False


def find_ghostscript():
    """Localiza o binário do Ghostscript se instalado no sistema."""
    for name in ("gswin64c", "gswin32c", "gs"):
        found = shutil.which(name)
        if found:
            return found
    for pattern in (
        r"C:\Program Files\gs\*\bin\gswin64c.exe",
        r"C:\Program Files (x86)\gs\*\bin\gswin32c.exe",
    ):
        matches = sorted(glob.glob(pattern), reverse=True)
        if matches:
            return matches[0]
    return None


def find_libreoffice():
    """Localiza o LibreOffice (soffice) para conversão Office -> PDF."""
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ):
        if os.path.exists(candidate):
            return candidate
    return None


GS_BIN = find_ghostscript()
SOFFICE_BIN = find_libreoffice()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024 * 1024  # Limite seguro de 3 GB
# Restringe CORS apenas para acesso local seguro (127.0.0.1, localhost e abertura direta file://)
CORS(
    app,
    resources={
        r"/*": {
            "origins": [
                "http://127.0.0.1:5001",
                "http://localhost:5001",
                "http://127.0.0.1:5500",
                "http://localhost:5500",
                "null",
            ]
        }
    },
)


@app.errorhandler(413)
def request_entity_too_large(_err):
    return jsonify({"error": "O arquivo enviado excede o limite máximo de 3 GB."}), 413


@app.after_request
def add_no_cache_headers(response):
    if request.path.startswith("/progress/") or request.path == "/status":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response

# Dicionário global de tarefas protegido por lock + limpeza automática por TTL
tasks = {}
tasks_lock = threading.Lock()
executor = ThreadPoolExecutor(max_workers=4)
TASK_TTL_SECONDS = 1800  # 30 minutos


def clean_stem(filename, fallback="documento"):
    """Extrai um nome-base limpo e seguro preservando o nome original do usuário."""
    if not filename:
        return fallback
    base = os.path.splitext(os.path.basename(filename))[0]
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(" ._")
    return cleaned[:120] if cleaned else fallback


def safe_remove(path):
    """Remove arquivo temporário silenciosamente se existir."""
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception as e:
        print(f"[WARN] Falha ao remover temp {path}: {e}")


def cleanup_task_files(task_data):
    """Remove todos os arquivos temporários associados a uma tarefa expirada."""
    paths_to_remove = []
    if task_data.get("file_path"):
        paths_to_remove.append(task_data["file_path"])
    if task_data.get("zip_path"):
        paths_to_remove.append(task_data["zip_path"])
    for f in task_data.get("_internal_files", []):
        if isinstance(f, dict) and f.get("path"):
            paths_to_remove.append(f["path"])
    for f in task_data.get("files", []):
        if isinstance(f, dict) and f.get("path"):
            paths_to_remove.append(f["path"])

    for p in set(paths_to_remove):
        safe_remove(p)


def cleanup_expired_tasks_loop():
    """Limpa periodicamente tarefas concluídas/com erro após o TTL."""
    while True:
        time.sleep(300)
        now = time.time()
        expired = []
        with tasks_lock:
            for tid, data in list(tasks.items()):
                if data.get("status") in ("completed", "error"):
                    created_at = data.get("created_at", now)
                    if now - created_at > TASK_TTL_SECONDS:
                        expired.append(tasks.pop(tid))
        for data in expired:
            cleanup_task_files(data)
        if expired:
            print(f"[INFO] Cleanup: {len(expired)} tarefa(s) expirada(s) removida(s).")


_cleanup_thread = threading.Thread(target=cleanup_expired_tasks_loop, daemon=True)
_cleanup_thread.start()


def create_task(filename):
    task_id = str(uuid.uuid4())
    with tasks_lock:
        tasks[task_id] = {
            "status": "queued",
            "progress": 0,
            "filename": filename,
            "orig_stem": clean_stem(filename),
            "created_at": time.time(),
        }
    return task_id


def update_task(task_id, **kwargs):
    with tasks_lock:
        if task_id in tasks:
            tasks[task_id].update(kwargs)


def get_task_stem(task_id, fallback="documento"):
    with tasks_lock:
        t = tasks.get(task_id, {})
        return t.get("orig_stem") or fallback


def parse_int_param(name, default):
    raw = request.form.get(name, default)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"Parâmetro '{name}' inválido: {raw}")


def parse_float_param(name, default):
    raw = request.form.get(name, default)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"Parâmetro '{name}' inválido: {raw}")


def parse_bool_param(name, default=False):
    raw = request.form.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("true", "1", "yes", "on")


def hex_to_rgb(hex_str):
    if not hex_str:
        return (0.0, 0.0, 0.0)
    hex_str = str(hex_str).strip().lstrip("#")
    if len(hex_str) == 3:
        hex_str = "".join(ch * 2 for ch in hex_str)
    if len(hex_str) == 6:
        try:
            return (
                int(hex_str[0:2], 16) / 255.0,
                int(hex_str[2:4], 16) / 255.0,
                int(hex_str[4:6], 16) / 255.0,
            )
        except ValueError:
            pass
    return (0.0, 0.0, 0.0)


def parse_page_ranges(ranges_str, total_pages):
    """
    Converte uma string de intervalos como '1-3, 5, 8-10' em lista de tuplas 0-based [(0, 2), (4, 4), (7, 9)].
    """
    if not ranges_str or not ranges_str.strip():
        return [(0, total_pages - 1)]

    result = []
    tokens = [t.strip() for t in ranges_str.split(",") if t.strip()]
    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-", 1)
            start_s, end_s = parts[0].strip(), parts[1].strip()
            start_p = int(start_s) if start_s else 1
            end_p = int(end_s) if end_s else total_pages
        else:
            start_p = end_p = int(tok)

        if start_p < 1 or end_p < 1 or start_p > total_pages:
            raise ValueError(f"Intervalo '{tok}' fora do limite do documento (1 a {total_pages}).")
        end_p = min(end_p, total_pages)
        if start_p > end_p:
            raise ValueError(f"Intervalo inválido '{tok}': página inicial maior que a final.")
        result.append((start_p - 1, end_p - 1))

    if not result:
        raise ValueError("Nenhum intervalo válido informado.")
    return result


# ==============================================================================
# 1. COMPRESSÃO AVANÇADA v4.0 (Delega ao motor dedicado pdf_compressor.py)
# ==============================================================================

def compress_worker(
    task_id,
    input_path,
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
):
    output_path = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(
            task_id,
            status="processing",
            progress=4,
            detail="Inicializando motor adaptativo v4.0 (DPI efetivo + QPDF + Ghostscript)...",
        )

        def _prog(p, msg=None):
            if msg:
                update_task(task_id, progress=p, detail=msg)
            else:
                update_task(task_id, progress=p)

        fd_out, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd_out)

        stats = compress_pdf_advanced(
            input_path=input_path,
            output_path=output_path,
            gs_bin=GS_BIN,
            level=level,
            dpi=dpi,
            quality=quality,
            max_dimension=max_dimension,
            grayscale=grayscale,
            bw_mode=bw_mode,
            strip_metadata=strip_metadata,
            linearize=linearize,
            target_size_kb=target_size_kb,
            allow_target_grayscale=allow_target_grayscale,
            progress_callback=_prog,
        )

        saved_bytes = stats["saved_bytes"]
        saved_percent = stats["saved_percent"]
        engine_label = stats["engine"]

        if level == "target" and target_size_kb > 0:
            if stats.get("target_reached"):
                detail_msg = (
                    f"Meta atingida com {engine_label}! Redução de {saved_percent}% "
                    f"({stats['optimized_images']} imagens otimizadas)."
                )
            else:
                detail_msg = (
                    f"Máxima redução alcançada ({saved_percent}% com {engine_label}), "
                    "mas o conteúdo mínimo do PDF superou a meta informada."
                )
        elif saved_bytes == 0 and not grayscale and not bw_mode:
            detail_msg = f"Arquivo já está no limite ótimo ({engine_label}). Mantido sem perda."
        else:
            dup_txt = f", {stats['deduplicated_images']} duplicata(s) eliminada(s)" if stats.get("deduplicated_images") else ""
            detail_msg = (
                f"Concluído com {engine_label}! Redução de {saved_percent}% "
                f"({stats['optimized_images']} imagens otimizadas{dup_txt})."
            )

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=detail_msg,
            file_path=output_path,
            filename=f"{stem}_comprimido.pdf",
            stats=stats,
        )
    except Exception as e:
        print(f"[ERROR] Compress task {task_id} failed: {e}")
        safe_remove(output_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        safe_remove(input_path)


def compress_batch_worker(
    task_id,
    files_data,
    temp_dir,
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
):
    internal_files = []
    zip_path = None
    try:
        total = len(files_data)
        update_task(task_id, status="processing", progress=3, detail=f"Iniciando compressão em lote de {total} PDF(s)...")

        total_orig = 0
        total_final = 0
        total_opt_imgs = 0
        total_dedup_imgs = 0
        used_names = set()

        for idx, item in enumerate(files_data):
            src_path = item["path"]
            orig_name = item["name"]
            stem = clean_stem(orig_name, f"documento_{idx + 1}")
            out_name = f"{stem}_comprimido.pdf"
            suffix_n = 2
            while out_name.lower() in used_names:
                out_name = f"{stem}_{suffix_n}_comprimido.pdf"
                suffix_n += 1
            used_names.add(out_name.lower())

            base_pct = int((idx / max(1, total)) * 90)
            span_pct = max(1, int(90 / max(1, total)))

            def _sub_prog(sub_p, sub_msg=None):
                overall = min(93, base_pct + int((sub_p / 100.0) * span_pct))
                label = f"[{idx + 1}/{total}] {orig_name}: {sub_msg}" if sub_msg else f"[{idx + 1}/{total}] Comprimindo {orig_name}..."
                update_task(task_id, progress=overall, detail=label)

            fd_out, out_path = tempfile.mkstemp(suffix=".pdf")
            os.close(fd_out)

            stats = compress_pdf_advanced(
                input_path=src_path,
                output_path=out_path,
                gs_bin=GS_BIN,
                level=level,
                dpi=dpi,
                quality=quality,
                max_dimension=max_dimension,
                grayscale=grayscale,
                bw_mode=bw_mode,
                strip_metadata=strip_metadata,
                linearize=linearize,
                target_size_kb=target_size_kb,
                allow_target_grayscale=allow_target_grayscale,
                progress_callback=_sub_prog,
            )

            total_orig += stats["orig_size"]
            total_final += stats["final_size"]
            total_opt_imgs += stats.get("optimized_images", 0)
            total_dedup_imgs += stats.get("deduplicated_images", 0)

            internal_files.append({
                "name": out_name,
                "orig_name": orig_name,
                "path": out_path,
                "orig_size": stats["orig_size"],
                "final_size": stats["final_size"],
                "saved_bytes": stats["saved_bytes"],
                "saved_percent": stats["saved_percent"],
                "engine": stats["engine"],
                "target_reached": stats.get("target_reached", True),
            })

        update_task(task_id, progress=95, detail="Empacotando PDFs comprimidos em arquivo .ZIP...")
        fd_z, zip_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd_z)
        zip_name = "pdfs_comprimidos_suite_pro.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f_item in internal_files:
                zf.write(f_item["path"], f_item["name"])

        total_saved = max(0, total_orig - total_final)
        total_pct = round((total_saved / total_orig * 100), 1) if total_orig > 0 else 0

        public_files = [
            {
                "index": i,
                "name": f["name"],
                "orig_name": f["orig_name"],
                "orig_size": f["orig_size"],
                "final_size": f["final_size"],
                "saved_bytes": f["saved_bytes"],
                "saved_percent": f["saved_percent"],
                "engine": f["engine"],
                "target_reached": f["target_reached"],
            }
            for i, f in enumerate(internal_files)
        ]

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Lote concluído! {total} arquivo(s) otimizado(s) com economia total de {total_pct}%.",
            _internal_files=internal_files,
            files=public_files,
            has_zip=True,
            zip_path=zip_path,
            zip_name=zip_name,
            file_path=zip_path,
            filename=zip_name,
            stats={
                "orig_size": total_orig,
                "final_size": total_final,
                "saved_bytes": total_saved,
                "saved_percent": total_pct,
                "optimized_images": total_opt_imgs,
                "deduplicated_images": total_dedup_imgs,
                "files_count": total,
            },
        )
    except Exception as e:
        print(f"[ERROR] Batch compress task {task_id} failed: {e}")
        safe_remove(zip_path)
        for f_item in internal_files:
            safe_remove(f_item.get("path"))
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro no lote: {e}")
    finally:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


# ==============================================================================
# 1B. COMPACTADOR ZIP PRO (Pastas, Turbo PDF, Senha, Volumes, Re-ZIP e Merge)
# ==============================================================================

def zip_create_worker(task_id, files_data, temp_dir, opts):
    work_out_dir = tempfile.mkdtemp(prefix="zip_res_")
    final_internal = []
    try:
        update_task(task_id, status="processing", progress=4, detail=f"Analisando {len(files_data)} arquivo(s) para o pacote ZIP...")

        def _prog(p, msg=None):
            if msg:
                update_task(task_id, progress=p, detail=msg)
            else:
                update_task(task_id, progress=p)

        res = create_smart_zip_archive(
            files_data=files_data,
            output_dir=work_out_dir,
            archive_name=opts.get("archive_name", "arquivos_suite_pro"),
            algorithm=opts.get("algorithm", "smart"),
            compress_level=opts.get("compress_level", 9),
            precompress_pdfs=opts.get("precompress_pdfs", True),
            pdf_level=opts.get("pdf_level", "recommended"),
            optimize_images=opts.get("optimize_images", False),
            flatten=opts.get("flatten", False),
            ignore_junk=opts.get("ignore_junk", True),
            password=opts.get("password", ""),
            split_volume_mb=opts.get("split_volume_mb", 0.0),
            gs_bin=GS_BIN,
            progress_callback=_prog,
        )

        # Copia cada volume final para arquivo temporário independente (limpo automaticamente pelo TTL)
        for item in res["outputs"]:
            fd, final_p = tempfile.mkstemp(suffix=".zip")
            os.close(fd)
            shutil.copy2(item["path"], final_p)
            final_internal.append({
                "name": item["name"],
                "path": final_p,
                "size": os.path.getsize(final_p),
                "files_count": item["files_count"],
            })

        public_files = [
            {"index": i, "name": f["name"], "size": f["size"], "files_count": f["files_count"]}
            for i, f in enumerate(final_internal)
        ]

        stats = res["stats"]
        pdf_note = f" ({stats['pdfs_optimized']} PDF(s) pré-otimizado(s))" if stats.get("pdfs_optimized") else ""
        vol_note = f" dividido em {len(final_internal)} pacotes" if len(final_internal) > 1 else ""
        detail = f"ZIP concluído{vol_note}! {stats['files_packed']} arquivo(s) compactado(s) com redução de {stats['saved_percent']}%{pdf_note}."

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=detail,
            _internal_files=final_internal,
            files=public_files,
            file_path=final_internal[0]["path"],
            filename=final_internal[0]["name"],
            stats=stats,
        )
    except Exception as e:
        print(f"[ERROR] ZIP create task {task_id} failed: {e}")
        for f in final_internal:
            safe_remove(f.get("path"))
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro ao criar ZIP: {e}")
    finally:
        if work_out_dir and os.path.exists(work_out_dir):
            shutil.rmtree(work_out_dir, ignore_errors=True)
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


def zip_reoptimize_worker(task_id, zip_path, opts):
    output_path = None
    try:
        stem = get_task_stem(task_id, "arquivo")
        update_task(task_id, status="processing", progress=5, detail="Abrindo ZIP para re-otimização Turbo...")

        def _prog(p, msg=None):
            if msg:
                update_task(task_id, progress=p, detail=msg)
            else:
                update_task(task_id, progress=p)

        fd, output_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd)

        stats = reoptimize_existing_zip(
            zip_path=zip_path,
            output_path=output_path,
            password=opts.get("password", ""),
            new_password=opts.get("new_password", ""),
            pdf_level=opts.get("pdf_level", "recommended"),
            optimize_images=opts.get("optimize_images", True),
            algorithm=opts.get("algorithm", "smart"),
            gs_bin=GS_BIN,
            progress_callback=_prog,
        )

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"ZIP re-otimizado! Redução de {stats['saved_percent']}% ({stats['pdfs_optimized']} PDF(s) otimizado(s)).",
            file_path=output_path,
            filename=f"{stem}_otimizado.zip",
            stats=stats,
        )
    except Exception as e:
        print(f"[ERROR] ZIP reoptimize task {task_id} failed: {e}")
        safe_remove(output_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        safe_remove(zip_path)


def zip_merge_pdfs_worker(task_id, zip_path, password=""):
    output_path = None
    try:
        stem = get_task_stem(task_id, "documentos")
        update_task(task_id, status="processing", progress=5, detail="Extraindo PDFs internos do arquivo ZIP...")

        def _prog(p, msg=None):
            if msg:
                update_task(task_id, progress=p, detail=msg)
            else:
                update_task(task_id, progress=p)

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)

        stats = merge_pdfs_inside_zip(
            zip_path=zip_path,
            output_pdf_path=output_path,
            password=password,
            progress_callback=_prog,
        )

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Concluído! {stats['pdfs_merged']} PDF(s) extraído(s) e unido(s) em {stats['total_pages']} páginas com sumário.",
            file_path=output_path,
            filename=f"{stem}_pdfs_unidos.pdf",
            stats=stats,
        )
    except Exception as e:
        print(f"[ERROR] ZIP merge PDFs task {task_id} failed: {e}")
        safe_remove(output_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        safe_remove(zip_path)


# ==============================================================================
# 1C. RECURSOS CORPORATIVOS v5.0 (Auto-Tarja LGPD, Comparador, Pipeline, Metadados)
# ==============================================================================

def lgpd_redact_worker(task_id, input_path, selections, fill_hex, label_text, scrub_metadata):
    output_path = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=10, detail="Aplicando redação irreversível LGPD...")

        def _prog(p, msg=None):
            update_task(task_id, progress=p, detail=msg) if msg else update_task(task_id, progress=p)

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)

        stats = apply_lgpd_redactions(
            input_path=input_path,
            output_path=output_path,
            selections=selections,
            fill_hex=fill_hex,
            label_text=label_text,
            scrub_metadata=scrub_metadata,
            progress_callback=_prog,
        )

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Anonimização LGPD concluída! {stats['redacted_occurrences']} dado(s) destruído(s) em {stats['pages_affected']} página(s).",
            file_path=output_path,
            filename=f"{stem}_anonimizado_LGPD.pdf",
            stats=stats,
        )
    except Exception as e:
        safe_remove(output_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro LGPD: {e}")
    finally:
        safe_remove(input_path)


def compare_pdfs_worker(task_id, path_a, path_b, name_a, name_b):
    report_path = None
    try:
        update_task(task_id, status="processing", progress=5, detail="Iniciando comparação visual e textual...")

        def _prog(p, msg=None):
            update_task(task_id, progress=p, detail=msg) if msg else update_task(task_id, progress=p)

        fd, report_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)

        result = compare_two_pdfs(
            path_a=path_a,
            path_b=path_b,
            report_pdf_path=report_path,
            name_a=name_a,
            name_b=name_b,
            progress_callback=_prog,
        )

        stem_a = clean_stem(name_a, "docA")[:40]
        stem_b = clean_stem(name_b, "docB")[:40]
        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Comparação concluída: {result['changed_pages']} de {result['total_pages_compared']} página(s) alterada(s) ({result['overall_similarity']}% similaridade).",
            file_path=report_path,
            filename=f"relatorio_diff_{stem_a}_vs_{stem_b}.pdf",
            comparison=result,
        )
    except Exception as e:
        safe_remove(report_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro na comparação: {e}")
    finally:
        safe_remove(path_a)
        safe_remove(path_b)


def pipeline_worker(task_id, files_data, temp_dir, config):
    output_path = None
    try:
        update_task(task_id, status="processing", progress=5, detail="Executando receita de automação em cadeia...")

        def _prog(p, msg=None):
            update_task(task_id, progress=p, detail=msg) if msg else update_task(task_id, progress=p)

        suffix = ".zip" if config.get("wrap_zip_enabled") else ".pdf"
        fd, output_path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)

        final_filename, steps_log, stats = run_automation_pipeline(
            files_data=files_data,
            config=config,
            output_path=output_path,
            gs_bin=GS_BIN,
            progress_callback=_prog,
        )

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Receita concluída com {len(steps_log)} etapa(s) executada(s)!",
            file_path=output_path,
            filename=final_filename,
            stats=stats,
        )
    except Exception as e:
        safe_remove(output_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro na receita: {e}")
    finally:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


def metadata_update_worker(task_id, input_path, fields, clear_all):
    output_path = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=30, detail="Atualizando propriedades e metadados do PDF...")

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        stats = update_pdf_metadata(input_path, output_path, fields=fields, clear_all=clear_all)

        suffix_lbl = "metadados_limpos" if clear_all else "propriedades"
        detail = "Todos os metadados ocultos e rastros de autoria foram removidos!" if clear_all else "Metadados do PDF atualizados com sucesso!"
        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=detail,
            file_path=output_path,
            filename=f"{stem}_{suffix_lbl}.pdf",
            stats=stats,
        )
    except Exception as e:
        safe_remove(output_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        safe_remove(input_path)


# ==============================================================================
# 2. DIVISÃO AVANÇADA DE PDF (Intervalos, Partes de Mesmo Tamanho, A cada N, ZIP)
# ==============================================================================

def split_worker(task_id, input_path, mode, start_page=1, end_page=0, num_parts=2, ranges_str="", merge_ranges=False, every_n=1):
    doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=5, detail="Abrindo documento PDF...")

        doc = fitz.open(input_path)
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("O documento PDF não possui páginas.")

        internal_files = []  # [{"name": str, "path": str, "size": int, "pages": str}]
        zip_path = None
        zip_name = f"{stem}_dividido.zip"

        if mode == "range":
            if ranges_str and ranges_str.strip():
                intervals = parse_page_ranges(ranges_str, total_pages)
            else:
                s = max(1, start_page)
                e = min(total_pages, end_page) if end_page > 0 else total_pages
                intervals = parse_page_ranges(f"{s}-{e}", total_pages)

            if merge_ranges and len(intervals) > 1:
                update_task(task_id, progress=35, detail="Extraindo e unificando intervalos selecionados...")
                new_doc = fitz.open()
                total_extracted = 0
                for s_idx, e_idx in intervals:
                    new_doc.insert_pdf(doc, from_page=s_idx, to_page=e_idx)
                    total_extracted += (e_idx - s_idx + 1)
                fd, out_path = tempfile.mkstemp(suffix=".pdf")
                os.close(fd)
                new_doc.save(out_path, garbage=4, deflate=True)
                new_doc.close()
                internal_files.append({
                    "name": f"{stem}_selecao.pdf",
                    "path": out_path,
                    "size": os.path.getsize(out_path),
                    "pages": f"{total_extracted} pág(s)",
                })
            else:
                for idx, (s_idx, e_idx) in enumerate(intervals):
                    pct = 15 + int(((idx + 1) / len(intervals)) * 70)
                    label_range = f"{s_idx + 1}" if s_idx == e_idx else f"{s_idx + 1}-{e_idx + 1}"
                    update_task(task_id, progress=pct, detail=f"Extraindo intervalo {label_range}...")

                    new_doc = fitz.open()
                    new_doc.insert_pdf(doc, from_page=s_idx, to_page=e_idx)
                    fd, out_path = tempfile.mkstemp(suffix=".pdf")
                    os.close(fd)
                    new_doc.save(out_path, garbage=4, deflate=True)
                    new_doc.close()

                    internal_files.append({
                        "name": f"{stem}_pag_{label_range}.pdf",
                        "path": out_path,
                        "size": os.path.getsize(out_path),
                        "pages": f"Págs. {label_range} ({e_idx - s_idx + 1} pág.)",
                    })

        elif mode == "every_n":
            step = max(1, every_n)
            chunks = [(i, min(i + step - 1, total_pages - 1)) for i in range(0, total_pages, step)]
            for idx, (s_idx, e_idx) in enumerate(chunks):
                pct = 10 + int(((idx + 1) / len(chunks)) * 75)
                label_range = f"{s_idx + 1}" if s_idx == e_idx else f"{s_idx + 1}-{e_idx + 1}"
                update_task(task_id, progress=pct, detail=f"Gerando bloco {idx + 1}/{len(chunks)} (págs. {label_range})...")

                new_doc = fitz.open()
                new_doc.insert_pdf(doc, from_page=s_idx, to_page=e_idx)
                fd, out_path = tempfile.mkstemp(suffix=".pdf")
                os.close(fd)
                new_doc.save(out_path, garbage=4, deflate=True)
                new_doc.close()

                internal_files.append({
                    "name": f"{stem}_bloco{idx + 1}_pags_{label_range}.pdf",
                    "path": out_path,
                    "size": os.path.getsize(out_path),
                    "pages": f"Págs. {label_range} ({e_idx - s_idx + 1} pág.)",
                })

        elif mode == "each":
            s_idx = max(0, start_page - 1)
            e_idx = min(total_pages, end_page) if end_page > 0 else total_pages
            if s_idx >= e_idx:
                raise ValueError(f"Intervalo inválido ({start_page} a {end_page}).")

            fd, zip_path = tempfile.mkstemp(suffix=".zip")
            os.close(fd)
            zip_name = f"{stem}_paginas_individuais.zip"
            count_pages = e_idx - s_idx

            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
                for step_i, p_idx in enumerate(range(s_idx, e_idx)):
                    pct = 10 + int(((step_i + 1) / count_pages) * 85)
                    update_task(task_id, progress=pct, detail=f"Separando página {p_idx + 1} de {total_pages}...")
                    new_doc = fitz.open()
                    new_doc.insert_pdf(doc, from_page=p_idx, to_page=p_idx)
                    pdf_bytes = new_doc.tobytes(garbage=4, deflate=True)
                    new_doc.close()
                    zipf.writestr(f"{stem}_pag_{p_idx + 1:03d}.pdf", pdf_bytes)

            internal_files.append({
                "name": zip_name,
                "path": zip_path,
                "size": os.path.getsize(zip_path),
                "pages": f"{count_pages} arquivos PDF no ZIP",
            })

        elif mode == "parts":
            num_parts = max(2, min(num_parts, total_pages))
            update_task(task_id, progress=10, detail="Calculando peso individual das páginas para equilibrar o tamanho...")

            page_sizes = []
            for i in range(total_pages):
                if i % 5 == 0 or i == total_pages - 1:
                    pct = 10 + int(((i + 1) / total_pages) * 35)
                    update_task(task_id, progress=pct, detail=f"Medindo densidade da página {i + 1}/{total_pages}...")
                single_page = fitz.open()
                single_page.insert_pdf(doc, from_page=i, to_page=i)
                page_bytes = single_page.tobytes(garbage=2, deflate=True)
                page_sizes.append(len(page_bytes))
                single_page.close()

            total_content_size = sum(page_sizes) or 1
            target_relative_size = total_content_size / num_parts

            split_points = [0]
            accumulated = 0
            parts_found = 1

            for i, p_size in enumerate(page_sizes):
                remaining_pages = total_pages - (i + 1)
                remaining_parts = num_parts - parts_found
                if remaining_parts <= 0:
                    break
                accumulated += p_size
                # Garante ao menos 1 página para cada parte restante
                if (accumulated >= target_relative_size and remaining_pages >= remaining_parts) or (remaining_pages == remaining_parts):
                    split_points.append(i + 1)
                    accumulated = 0
                    parts_found += 1

            split_points.append(total_pages)

            for i in range(len(split_points) - 1):
                p_start = split_points[i]
                p_end = split_points[i + 1]
                if p_start >= p_end:
                    continue

                pct = 45 + int(((i + 1) / num_parts) * 45)
                label_range = f"{p_start + 1}" if p_start + 1 == p_end else f"{p_start + 1}-{p_end}"
                update_task(task_id, progress=pct, detail=f"Gerando Parte {i + 1} (págs. {label_range})...")

                new_doc = fitz.open()
                new_doc.insert_pdf(doc, from_page=p_start, to_page=p_end - 1)
                fd, out_path = tempfile.mkstemp(suffix=".pdf")
                os.close(fd)
                new_doc.save(out_path, garbage=4, deflate=True)
                new_doc.close()

                internal_files.append({
                    "name": f"{stem}_parte{i + 1}.pdf",
                    "path": out_path,
                    "size": os.path.getsize(out_path),
                    "pages": f"Págs. {label_range} ({p_end - p_start} pág.)",
                })
        else:
            raise ValueError(f"Modo de divisão desconhecido: {mode}")

        doc.close()
        doc = None

        # Se gerou múltiplos PDFs, cria também pacote ZIP para download único com 1 clique
        if len(internal_files) > 1 and zip_path is None:
            update_task(task_id, progress=95, detail="Empacotando partes em arquivo ZIP...")
            fd_z, zip_path = tempfile.mkstemp(suffix=".zip")
            os.close(fd_z)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
                for f_item in internal_files:
                    zipf.write(f_item["path"], f_item["name"])

        public_files = [
            {"index": idx, "name": f["name"], "size": f["size"], "pages": f["pages"]}
            for idx, f in enumerate(internal_files)
        ]

        main_path = zip_path if (zip_path and len(internal_files) > 1) else internal_files[0]["path"]
        main_name = zip_name if (zip_path and len(internal_files) > 1) else internal_files[0]["name"]

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Concluído! {len(internal_files)} arquivo(s) gerado(s).",
            _internal_files=internal_files,
            files=public_files,
            has_zip=bool(zip_path),
            zip_path=zip_path,
            zip_name=zip_name,
            file_path=main_path,
            filename=main_name,
        )
    except Exception as e:
        print(f"[ERROR] Split task {task_id} failed: {e}")
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


# ==============================================================================
# 3. MESCLAR PDFs NO SERVIDOR (Alta Performance + Preservação de Sumário)
# ==============================================================================

def merge_worker(task_id, files_data, temp_dir):
    merged_doc = None
    try:
        update_task(task_id, status="processing", progress=5, detail="Mesclando documentos PDF...")
        merged_doc = fitz.open()
        toc = []
        current_page_offset = 0

        for idx, item in enumerate(files_data):
            pct = 10 + int(((idx + 1) / len(files_data)) * 80)
            update_task(task_id, progress=pct, detail=f"Adicionando {item['name']} ({idx + 1}/{len(files_data)})...")
            src = fitz.open(item["path"])
            src_pages = len(src)
            if src_pages > 0:
                # Preserva marcadores existentes ou cria marcador por arquivo mesclado
                src_toc = src.get_toc()
                toc.append([1, os.path.splitext(item["name"])[0], current_page_offset + 1])
                for entry in src_toc:
                    toc.append([entry[0] + 1, entry[1], entry[2] + current_page_offset])
                merged_doc.insert_pdf(src)
                current_page_offset += src_pages
            src.close()

        if len(toc) > 1:
            try:
                merged_doc.set_toc(toc)
            except Exception:
                pass

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        merged_doc.save(output_path, garbage=4, deflate=True)
        total_merged_pages = len(merged_doc)
        merged_doc.close()
        merged_doc = None

        first_stem = clean_stem(files_data[0]["name"], "documentos")
        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Concluído! {len(files_data)} arquivos unidos ({total_merged_pages} páginas no total).",
            file_path=output_path,
            filename=f"{first_stem}_mesclado.pdf",
        )
    except Exception as e:
        print(f"[ERROR] Merge task {task_id} failed: {e}")
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if merged_doc is not None:
            try:
                merged_doc.close()
            except Exception:
                pass
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


# ==============================================================================
# 4. CONVERSORES (Word, Excel, PPTX, HTML, PDF->Imagens, Imagens->PDF, Office->PDF)
# ==============================================================================

def convert_to_txt_worker(task_id, input_path):
    doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=10, detail="Extraindo texto estruturado do PDF...")

        doc = fitz.open(input_path)
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("Documento PDF vazio.")

        chunks = []
        non_empty_pages = 0
        for i in range(total_pages):
            pct = 10 + int(((i + 1) / total_pages) * 82)
            if i % 5 == 0 or i == total_pages - 1:
                update_task(task_id, progress=pct, detail=f"Lendo página {i + 1}/{total_pages}...")
            try:
                page_txt = doc[i].get_text("text", sort=True).strip()
            except TypeError:
                page_txt = doc[i].get_text("text").strip()
            if page_txt:
                non_empty_pages += 1
            chunks.append(f"=== Página {i + 1} de {total_pages} ===\n{page_txt}\n")

        fd, output_path = tempfile.mkstemp(suffix=".txt")
        os.close(fd)
        with open(output_path, "w", encoding="utf-8") as f_out:
            f_out.write("\n".join(chunks))

        note = (
            f"Texto extraído de {non_empty_pages}/{total_pages} página(s)!"
            if non_empty_pages > 0
            else "PDF sem camada de texto selecionável (provavelmente escaneado como imagem)."
        )
        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=note,
            file_path=output_path,
            filename=f"{stem}.txt",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def convert_to_word_worker(task_id, input_path):
    try:
        from pdf2docx import Converter

        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=15, detail="Iniciando motor PDF2Docx...")

        fd, output_path = tempfile.mkstemp(suffix=".docx")
        os.close(fd)

        cv = Converter(input_path)
        update_task(task_id, progress=45, detail="Convertendo parágrafos, tabelas e imagens para DOCX...")
        cv.convert(output_path, start=0, end=None)
        cv.close()

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail="Conversão para Word (.DOCX) concluída!",
            file_path=output_path,
            filename=f"{stem}.docx",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        safe_remove(input_path)


def convert_to_excel_worker(task_id, input_path):
    doc = None
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        stem = get_task_stem(task_id, "planilha")
        update_task(task_id, status="processing", progress=10, detail="Abrindo documento PDF...")

        doc = fitz.open(input_path)
        total_pages = len(doc)

        wb = openpyxl.Workbook()
        wb.remove(wb.active)

        header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="1E40AF", end_color="1E40AF", fill_type="solid")
        data_font = Font(name="Segoe UI", size=10)
        thin_border = Border(
            left=Side(style="thin", color="E2E8F0"),
            right=Side(style="thin", color="E2E8F0"),
            top=Side(style="thin", color="E2E8F0"),
            bottom=Side(style="thin", color="E2E8F0"),
        )

        tables_found_total = 0

        for page_num in range(total_pages):
            progress = 10 + int((page_num / max(1, total_pages)) * 80)
            update_task(task_id, progress=progress, detail=f"Extraindo tabelas da página {page_num + 1}/{total_pages}...")

            page = doc[page_num]
            tables_finder = page.find_tables()
            found_tables = list(tables_finder.tables) if hasattr(tables_finder, "tables") else list(tables_finder)

            ws = wb.create_sheet(title=f"Pagina {page_num + 1}")

            if found_tables:
                current_row = 1
                for t_idx, table in enumerate(found_tables):
                    tables_found_total += 1
                    ws.cell(row=current_row, column=1, value=f"Tabela {t_idx + 1} (Página {page_num + 1})")
                    ws.cell(row=current_row, column=1).font = Font(name="Segoe UI", size=12, bold=True, color="1E40AF")
                    current_row += 2

                    data = table.extract()
                    if not data:
                        continue

                    for r_idx, row_data in enumerate(data):
                        for c_idx, val in enumerate(row_data):
                            cell = ws.cell(row=current_row, column=c_idx + 1, value=val)
                            cell.font = data_font
                            cell.border = thin_border
                            if r_idx == 0:
                                cell.font = header_font
                                cell.fill = header_fill
                                cell.alignment = Alignment(horizontal="center")
                        current_row += 1
                    current_row += 2
            else:
                blocks = page.get_text("blocks")
                blocks.sort(key=lambda b: (b[1], b[0]))

                current_row = 1
                ws.cell(row=current_row, column=1, value=f"Texto Extraído (Página {page_num + 1})")
                ws.cell(row=current_row, column=1).font = Font(name="Segoe UI", size=12, bold=True, color="64748B")
                current_row += 2

                for block in blocks:
                    for line in block[4].strip().split("\n"):
                        parts = [p.strip() for p in re.split(r"\s{2,}|\t", line) if p.strip()]
                        if not parts:
                            continue
                        for c_idx, part in enumerate(parts):
                            cell = ws.cell(row=current_row, column=c_idx + 1, value=part)
                            cell.font = data_font
                        current_row += 1
                    current_row += 1

            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    if cell.value:
                        max_len = max(max_len, min(60, len(str(cell.value))))
                ws.column_dimensions[col_letter].width = max(max_len + 3, 10)

        if not wb.sheetnames:
            wb.create_sheet(title="Sem dados")

        update_task(task_id, progress=92, detail="Salvando planilha Excel (.XLSX)...")
        fd, output_path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        wb.save(output_path)

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Conversão concluída! {tables_found_total} tabela(s) estruturada(s) detectada(s).",
            file_path=output_path,
            filename=f"{stem}.xlsx",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def _build_openxml_pptx(slide_images, slide_w_pt, slide_h_pt, output_path):
    """
    Constrói um arquivo PowerPoint (.pptx) OpenXML 100% compatível sem exigir bibliotecas extras.
    slide_images: lista de bytes JPEG.
    """
    cx = max(914400, int(round(slide_w_pt * 12700)))
    cy = max(914400, int(round(slide_h_pt * 12700)))

    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
        overrides = [
            '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>',
            '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>',
            '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>',
            '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>',
        ]
        for idx in range(1, len(slide_images) + 1):
            overrides.append(
                f'<Override PartName="/ppt/slides/slide{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
            )

        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="jpg" ContentType="image/jpeg"/>'
            + "".join(overrides)
            + "</Types>"
        )
        zf.writestr("[Content_Types].xml", content_types)

        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>'
            "</Relationships>"
        )
        zf.writestr("_rels/.rels", root_rels)

        sld_ids = []
        pres_rels_items = [
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>',
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>',
        ]
        for idx in range(1, len(slide_images) + 1):
            rid = f"rId{idx + 2}"
            sld_ids.append(f'<p:sldId id="{255 + idx}" r:id="{rid}"/>')
            pres_rels_items.append(
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{idx}.xml"/>'
            )

        presentation_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
            f'<p:sldIdLst>{"".join(sld_ids)}</p:sldIdLst>'
            f'<p:sldSz cx="{cx}" cy="{cy}"/>'
            '<p:notesSz cx="6858000" cy="9144000"/>'
            "</p:presentation>"
        )
        zf.writestr("ppt/presentation.xml", presentation_xml)
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(pres_rels_items)
            + "</Relationships>",
        )

        slide_master_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
            '<p:cSld><p:spTree>'
            '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
            '</p:spTree></p:cSld>'
            '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
            '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
            "</p:sldMaster>"
        )
        zf.writestr("ppt/slideMasters/slideMaster1.xml", slide_master_xml)
        zf.writestr(
            "ppt/slideMasters/_rels/slideMaster1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>'
            "</Relationships>",
        )

        slide_layout_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
            'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank" preserve="1">'
            '<p:cSld name="Blank"><p:spTree>'
            '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
            '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
            '</p:spTree></p:cSld>'
            '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>'
            "</p:sldLayout>"
        )
        zf.writestr("ppt/slideLayouts/slideLayout1.xml", slide_layout_xml)
        zf.writestr(
            "ppt/slideLayouts/_rels/slideLayout1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
            "</Relationships>",
        )

        theme_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office Theme">'
            '<a:themeElements>'
            '<a:clrScheme name="Office">'
            '<a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>'
            '<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>'
            '<a:dk2><a:srgbClr val="1F497D"/></a:dk2>'
            '<a:lt2><a:srgbClr val="EEECE1"/></a:lt2>'
            '<a:accent1><a:srgbClr val="4F81BD"/></a:accent1>'
            '<a:accent2><a:srgbClr val="C0504D"/></a:accent2>'
            '<a:accent3><a:srgbClr val="9BBB59"/></a:accent3>'
            '<a:accent4><a:srgbClr val="8064A2"/></a:accent4>'
            '<a:accent5><a:srgbClr val="4BACC6"/></a:accent5>'
            '<a:accent6><a:srgbClr val="F79646"/></a:accent6>'
            '<a:hlink><a:srgbClr val="0000FF"/></a:hlink>'
            '<a:folHlink><a:srgbClr val="800080"/></a:folHlink>'
            '</a:clrScheme>'
            '<a:fontScheme name="Office">'
            '<a:majorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
            '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont>'
            '</a:fontScheme>'
            '<a:fmtScheme name="Office">'
            '<a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
            '<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
            '<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>'
            '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>'
            '</a:fmtScheme>'
            '</a:themeElements>'
            "</a:theme>"
        )
        zf.writestr("ppt/theme/theme1.xml", theme_xml)

        for idx, img_bytes in enumerate(slide_images, start=1):
            zf.writestr(f"ppt/media/slide{idx}.jpg", img_bytes)
            slide_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                '<p:cSld><p:spTree>'
                '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
                '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
                '<p:pic>'
                f'<p:nvPicPr><p:cNvPr id="2" name="Slide {idx}"/><p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr>'
                '<p:blipFill><a:blip r:embed="rId2"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
                f'<p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
                '</p:pic>'
                '</p:spTree></p:cSld>'
                '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>'
                "</p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{idx}.xml", slide_xml)
            zf.writestr(
                f"ppt/slides/_rels/slide{idx}.xml.rels",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
                f'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/slide{idx}.jpg"/>'
                "</Relationships>",
            )


def convert_to_ppt_worker(task_id, input_path):
    doc = None
    try:
        stem = get_task_stem(task_id, "apresentacao")
        update_task(task_id, status="processing", progress=10, detail="Renderizando páginas em alta definição para slides...")

        doc = fitz.open(input_path)
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("Documento PDF vazio.")

        first_rect = doc[0].rect
        slide_images = []

        for i in range(total_pages):
            pct = 10 + int(((i + 1) / total_pages) * 75)
            update_task(task_id, progress=pct, detail=f"Convertendo página {i + 1}/{total_pages} em slide...")
            pix = doc[i].get_pixmap(dpi=180, alpha=False)
            slide_images.append(pix.tobytes("jpeg", jpg_quality=88))

        fd, output_path = tempfile.mkstemp(suffix=".pptx")
        os.close(fd)

        update_task(task_id, progress=90, detail="Montando apresentação PowerPoint (.PPTX)...")
        _build_openxml_pptx(slide_images, first_rect.width, first_rect.height, output_path)

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Apresentação PowerPoint gerada com {total_pages} slide(s)!",
            file_path=output_path,
            filename=f"{stem}.pptx",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def convert_pdf_to_images_worker(task_id, input_path, img_format="png", dpi=150):
    doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        img_format = "jpeg" if img_format.lower() in ("jpg", "jpeg") else "png"
        ext = "jpg" if img_format == "jpeg" else "png"
        dpi = max(72, min(300, dpi))

        update_task(task_id, status="processing", progress=10, detail=f"Renderizando páginas em {ext.upper()} ({dpi} DPI)...")
        doc = fitz.open(input_path)
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("Documento PDF vazio.")

        if total_pages == 1:
            pix = doc[0].get_pixmap(dpi=dpi, alpha=False)
            fd, out_path = tempfile.mkstemp(suffix=f".{ext}")
            os.close(fd)
            pix.save(out_path)
            update_task(
                task_id,
                progress=100,
                status="completed",
                detail=f"Página exportada em {ext.upper()} ({dpi} DPI)!",
                file_path=out_path,
                filename=f"{stem}_pag1.{ext}",
            )
            return

        fd, zip_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for i in range(total_pages):
                pct = 10 + int(((i + 1) / total_pages) * 85)
                update_task(task_id, progress=pct, detail=f"Renderizando página {i + 1} de {total_pages}...")
                pix = doc[i].get_pixmap(dpi=dpi, alpha=False)
                img_bytes = pix.tobytes(img_format, jpg_quality=90) if img_format == "jpeg" else pix.tobytes("png")
                zf.writestr(f"{stem}_pag_{i + 1:03d}.{ext}", img_bytes)

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Concluído! {total_pages} páginas exportadas em {ext.upper()} ({dpi} DPI).",
            file_path=zip_path,
            filename=f"{stem}_{ext}.zip",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def convert_images_to_pdf_worker(task_id, files_data, page_layout="fit", temp_dir=None):
    pdf_out = None
    try:
        update_task(task_id, status="processing", progress=10, detail=f"Convertendo {len(files_data)} imagem(ns) em PDF...")
        pdf_out = fitz.open()

        for idx, item in enumerate(files_data):
            pct = 10 + int(((idx + 1) / len(files_data)) * 80)
            update_task(task_id, progress=pct, detail=f"Inserindo {item['name']} ({idx + 1}/{len(files_data)})...")

            with Image.open(item["path"]) as im:
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[3])
                    im = bg
                elif im.mode != "RGB":
                    im = im.convert("RGB")

                w_px, h_px = im.size
                img_buf = io.BytesIO()
                im.save(img_buf, format="JPEG", quality=90, optimize=True)
                img_bytes = img_buf.getvalue()

            if page_layout == "a4_portrait":
                pw, ph, margin = 595.0, 842.0, 28.0
                page = pdf_out.new_page(width=pw, height=ph)
                avail_w, avail_h = pw - 2 * margin, ph - 2 * margin
                scale = min(avail_w / max(1, w_px), avail_h / max(1, h_px))
                dw, dh = w_px * scale, h_px * scale
                x0, y0 = (pw - dw) / 2, (ph - dh) / 2
                page.insert_image(fitz.Rect(x0, y0, x0 + dw, y0 + dh), stream=img_bytes)
            elif page_layout == "a4_landscape":
                pw, ph, margin = 842.0, 595.0, 28.0
                page = pdf_out.new_page(width=pw, height=ph)
                avail_w, avail_h = pw - 2 * margin, ph - 2 * margin
                scale = min(avail_w / max(1, w_px), avail_h / max(1, h_px))
                dw, dh = w_px * scale, h_px * scale
                x0, y0 = (pw - dw) / 2, (ph - dh) / 2
                page.insert_image(fitz.Rect(x0, y0, x0 + dw, y0 + dh), stream=img_bytes)
            else:
                # Ajuste exato à proporção da imagem (base 72pt = 96dpi equivalente)
                pw = max(72.0, w_px * 0.75)
                ph = max(72.0, h_px * 0.75)
                page = pdf_out.new_page(width=pw, height=ph)
                page.insert_image(fitz.Rect(0, 0, pw, ph), stream=img_bytes)

        fd, out_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        pdf_out.save(out_path, garbage=4, deflate=True)
        pdf_out.close()
        pdf_out = None

        first_stem = clean_stem(files_data[0]["name"], "imagens")
        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"PDF gerado com sucesso a partir de {len(files_data)} imagem(ns)!",
            file_path=out_path,
            filename=f"{first_stem}_imagens.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if pdf_out is not None:
            try:
                pdf_out.close()
            except Exception:
                pass
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


def convert_office_to_pdf_worker(task_id, input_path, ext):
    temp_out_dir = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=15, detail="Iniciando conversão Office para PDF...")

        temp_out_dir = tempfile.mkdtemp()
        expected_out = os.path.join(temp_out_dir, "output.pdf")

        # 1. Tenta LibreOffice se disponível
        if SOFFICE_BIN:
            update_task(task_id, progress=40, detail="Convertendo com LibreOffice (modo headless)...")
            subprocess.run(
                [SOFFICE_BIN, "--headless", "--convert-to", "pdf", "--outdir", temp_out_dir, input_path],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
            )
            generated_pdfs = glob.glob(os.path.join(temp_out_dir, "*.pdf"))
            if generated_pdfs:
                expected_out = generated_pdfs[0]

        # 2. Fallback nativo Windows via automação COM do Microsoft Office (Word / Excel / PowerPoint)
        elif sys.platform == "win32":
            update_task(task_id, progress=40, detail="Convertendo com Microsoft Office instalado no Windows...")
            env = os.environ.copy()
            env["AGY_SRC_FILE"] = os.path.abspath(input_path)
            env["AGY_DST_PDF"] = os.path.abspath(expected_out)

            if ext in (".doc", ".docx", ".rtf"):
                ps_script = (
                    "$ErrorActionPreference='Stop'; "
                    "$app = New-Object -ComObject Word.Application; $app.Visible = $false; $app.DisplayAlerts = 0; "
                    "try { $doc = $app.Documents.Open($env:AGY_SRC_FILE, $false, $true); "
                    "$doc.SaveAs([ref]$env:AGY_DST_PDF, [ref]17); $doc.Close($false); } "
                    "finally { $app.Quit(); [void][System.Runtime.Interopservices.Marshal]::ReleaseComObject($app); }"
                )
            elif ext in (".xls", ".xlsx", ".csv"):
                ps_script = (
                    "$ErrorActionPreference='Stop'; "
                    "$app = New-Object -ComObject Excel.Application; $app.Visible = $false; $app.DisplayAlerts = $false; "
                    "try { $wb = $app.Workbooks.Open($env:AGY_SRC_FILE, 0, $true); "
                    "$wb.ExportAsFixedFormat(0, $env:AGY_DST_PDF); $wb.Close($false); } "
                    "finally { $app.Quit(); [void][System.Runtime.Interopservices.Marshal]::ReleaseComObject($app); }"
                )
            elif ext in (".ppt", ".pptx"):
                ps_script = (
                    "$ErrorActionPreference='Stop'; "
                    "$app = New-Object -ComObject PowerPoint.Application; "
                    "try { $pres = $app.Presentations.Open($env:AGY_SRC_FILE, -1, 0, 0); "
                    "$pres.SaveAs($env:AGY_DST_PDF, 32); $pres.Close(); } "
                    "finally { $app.Quit(); [void][System.Runtime.Interopservices.Marshal]::ReleaseComObject($app); }"
                )
            else:
                raise ValueError(f"Formato Office '{ext}' não suportado.")

            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
                text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    "Não foi possível converter usando Microsoft Office ou LibreOffice. "
                    "Verifique se o Microsoft Office ou o LibreOffice está instalado neste computador."
                )
        else:
            raise RuntimeError("Instale o LibreOffice para converter arquivos Word/Excel/PPT em PDF.")

        if not os.path.exists(expected_out) or os.path.getsize(expected_out) == 0:
            raise RuntimeError("A conversão não gerou um arquivo PDF válido.")

        fd, final_pdf = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        shutil.copy2(expected_out, final_pdf)

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail="Conversão para PDF concluída com sucesso!",
            file_path=final_pdf,
            filename=f"{stem}.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        safe_remove(input_path)
        if temp_out_dir and os.path.exists(temp_out_dir):
            shutil.rmtree(temp_out_dir, ignore_errors=True)


def convert_html_worker(task_id, files_data, temp_dir=None):
    try:
        update_task(task_id, status="processing", progress=5, detail=f"Iniciando conversão de {len(files_data)} arquivo(s) HTML...")
        output_files = []

        for i, file_info in enumerate(files_data):
            file_path = file_info["path"]
            original_name = file_info["name"]
            base_name = clean_stem(original_name, f"pagina_{i + 1}")

            pct = 10 + int(((i + 1) / len(files_data)) * 80)
            update_task(task_id, progress=pct, detail=f"Convertendo {original_name}...")

            try:
                fd, output_path = tempfile.mkstemp(suffix=".pdf")
                os.close(fd)
                with open(file_path, "rb") as source_html, open(output_path, "wb") as output_pdf:
                    pisa_status = pisa.CreatePDF(source_html, dest=output_pdf)

                if pisa_status.err:
                    safe_remove(output_path)
                    continue

                output_files.append({"name": f"{base_name}.pdf", "path": output_path})
            except Exception as e:
                print(f"[ERROR] Failed to convert {original_name}: {e}")
            finally:
                safe_remove(file_path)

        if not output_files:
            raise RuntimeError("Nenhum arquivo HTML pôde ser convertido em PDF.")

        if len(output_files) == 1:
            final_path = output_files[0]["path"]
            final_name = output_files[0]["name"]
        else:
            update_task(task_id, progress=94, detail="Compactando PDFs convertidos em ZIP...")
            fd, zip_path = tempfile.mkstemp(suffix=".zip")
            os.close(fd)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
                for f in output_files:
                    zipf.write(f["path"], f["name"])
                    safe_remove(f["path"])
            final_path = zip_path
            final_name = "html_convertidos.zip"

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Conversão concluída ({len(output_files)} arquivo(s))!",
            file_path=final_path,
            filename=final_name,
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)


# ==============================================================================
# 5. SEGURANÇA & MARCA D'ÁGUA (Proteger AES-256, Desbloquear, Marca d'Água)
# ==============================================================================

def protect_worker(task_id, input_path, user_password, owner_password, allow_print=True, allow_copy=False):
    doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=25, detail="Aplicando criptografia forte AES-256...")

        owner_pwd = owner_password if owner_password else user_password
        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)

        if HAS_PIKEPDF:
            with pikepdf.open(input_path) as pdf:
                perms = pikepdf.Permissions(
                    extract=allow_copy,
                    print_lowres=allow_print,
                    print_highres=allow_print,
                    modify_annotation=False,
                    modify_assembly=False,
                    modify_form=False,
                    modify_other=False,
                )
                pdf.save(
                    output_path,
                    encryption=pikepdf.Encryption(
                        user=user_password,
                        owner=owner_pwd,
                        R=6,  # AES-256
                        allow=perms,
                    ),
                )
        else:
            doc = fitz.open(input_path)
            perm_flags = 0
            if allow_print:
                perm_flags |= fitz.PDF_PERM_PRINT | fitz.PDF_PERM_PRINT_HQ
            if allow_copy:
                perm_flags |= fitz.PDF_PERM_COPY
            doc.save(
                output_path,
                encryption=fitz.PDF_ENCRYPT_AES_256,
                user_pw=user_password,
                owner_pw=owner_pwd,
                permissions=perm_flags,
            )
            doc.close()
            doc = None

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail="PDF protegido com criptografia AES-256!",
            file_path=output_path,
            filename=f"{stem}_protegido.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def unlock_worker(task_id, input_path, password):
    doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=25, detail="Verificando credenciais e removendo criptografia...")

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)

        if HAS_PIKEPDF:
            try:
                with pikepdf.open(input_path, password=password or "") as pdf:
                    pdf.save(output_path)
            except pikepdf.PasswordError:
                safe_remove(output_path)
                raise ValueError("Senha incorreta para desbloquear este PDF.")
        else:
            doc = fitz.open(input_path)
            if doc.is_encrypted:
                if not doc.authenticate(password or ""):
                    safe_remove(output_path)
                    raise ValueError("Senha incorreta para desbloquear este PDF.")
            doc.save(output_path, encryption=fitz.PDF_ENCRYPT_NONE, garbage=4, deflate=True)
            doc.close()
            doc = None

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail="Senha removida com sucesso! O PDF agora está desbloqueado.",
            file_path=output_path,
            filename=f"{stem}_desbloqueado.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def watermark_worker(task_id, input_path, wm_type="text", text="CONFIDENCIAL", img_bytes=None, position="diagonal", opacity=0.25, font_size=44, color_hex="#1e40af"):
    doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=15, detail="Aplicando marca d'água nas páginas...")

        doc = fitz.open(input_path)
        total_pages = len(doc)
        rgb = hex_to_rgb(color_hex)
        opacity = max(0.05, min(0.95, opacity))
        font_size = max(10, min(140, font_size))

        # Se for imagem com opacidade reduzida, ajusta canal alfa via Pillow
        processed_img_bytes = None
        img_aspect = 1.0
        if wm_type == "image" and img_bytes:
            with Image.open(io.BytesIO(img_bytes)) as im:
                rgba = im.convert("RGBA")
                w_im, h_im = rgba.size
                img_aspect = h_im / max(1, w_im)
                alpha = rgba.split()[3].point(lambda p: int(p * opacity))
                rgba.putalpha(alpha)
                buf = io.BytesIO()
                rgba.save(buf, format="PNG")
                processed_img_bytes = buf.getvalue()

        for idx, page in enumerate(doc):
            if idx % 5 == 0 or idx == total_pages - 1:
                pct = 15 + int(((idx + 1) / max(1, total_pages)) * 75)
                update_task(task_id, progress=pct, detail=f"Marcando página {idx + 1}/{total_pages}...")

            rect = page.rect
            pw, ph = rect.width, rect.height

            if wm_type == "image" and processed_img_bytes:
                target_w = pw * 0.42
                target_h = target_w * img_aspect
                if position == "header":
                    cx, cy = pw / 2, max(40, target_h / 2 + 20)
                elif position == "footer":
                    cx, cy = pw / 2, min(ph - 40, ph - target_h / 2 - 20)
                else:
                    cx, cy = pw / 2, ph / 2
                img_rect = fitz.Rect(cx - target_w / 2, cy - target_h / 2, cx + target_w / 2, cy + target_h / 2)
                page.insert_image(img_rect, stream=processed_img_bytes, overlay=True)
            else:
                text_width = fitz.get_text_length(text, fontname="helv", fontsize=font_size)
                if position == "header":
                    pt = fitz.Point((pw - text_width) / 2, 36 + font_size * 0.35)
                    page.insert_text(pt, text, fontsize=font_size, fontname="helv", color=rgb, fill_opacity=opacity, overlay=True)
                elif position == "footer":
                    pt = fitz.Point((pw - text_width) / 2, ph - 28)
                    page.insert_text(pt, text, fontsize=font_size, fontname="helv", color=rgb, fill_opacity=opacity, overlay=True)
                elif position == "mosaic":
                    tile_fs = max(14, int(font_size * 0.55))
                    tw = fitz.get_text_length(text, fontname="helv", fontsize=tile_fs)
                    step_x = max(160, int(tw + 90))
                    step_y = max(130, tile_fs * 4)
                    for y_pos in range(60, int(ph), step_y):
                        for x_pos in range(40, int(pw), step_x):
                            pivot = fitz.Point(x_pos + tw / 2, y_pos)
                            page.insert_text(
                                fitz.Point(x_pos, y_pos),
                                text,
                                fontsize=tile_fs,
                                fontname="helv",
                                color=rgb,
                                fill_opacity=opacity,
                                morph=(pivot, fitz.Matrix(-35)),
                                overlay=True,
                            )
                else:
                    # Diagonal central (45 graus) ou horizontal central
                    angle = -45 if position == "diagonal" else 0
                    cx, cy = pw / 2, ph / 2
                    pt = fitz.Point(cx - text_width / 2, cy + font_size * 0.3)
                    pivot = fitz.Point(cx, cy)
                    page.insert_text(
                        pt,
                        text,
                        fontsize=font_size,
                        fontname="helv",
                        color=rgb,
                        fill_opacity=opacity,
                        morph=(pivot, fitz.Matrix(angle)),
                        overlay=True,
                    )

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        doc.save(output_path, garbage=4, deflate=True)
        doc.close()
        doc = None

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Marca d'água aplicada em {total_pages} página(s)!",
            file_path=output_path,
            filename=f"{stem}_marcadagua.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


# ==============================================================================
# 6. ORGANIZADOR, EXTRATOR DE IMAGENS, ASSINATURA/CARIMBO E EDITOR VISUAL
# ==============================================================================

def organize_worker(task_id, input_path, page_instructions):
    doc = None
    new_doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=10, detail="Reorganizando e girando páginas...")

        doc = fitz.open(input_path)
        new_doc = fitz.open()

        default_w = doc[0].rect.width if len(doc) > 0 else 595.0
        default_h = doc[0].rect.height if len(doc) > 0 else 842.0

        total_items = max(1, len(page_instructions))
        for idx, item in enumerate(page_instructions):
            if item.get("blank"):
                new_doc.new_page(width=default_w, height=default_h)
                rot = int(item.get("rotate", 0)) % 360
                if rot:
                    new_doc[-1].set_rotation(rot)
            else:
                p_num = int(item.get("page", 0))
                rotation = int(item.get("rotate", 0)) % 360
                if 0 <= p_num < len(doc):
                    new_doc.insert_pdf(doc, from_page=p_num, to_page=p_num)
                    if rotation:
                        current_rot = new_doc[-1].rotation or 0
                        new_doc[-1].set_rotation((current_rot + rotation) % 360)

            update_task(task_id, progress=10 + int(((idx + 1) / total_items) * 80))

        if len(new_doc) == 0:
            raise ValueError("Nenhuma página válida restante para gerar o PDF.")

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        new_doc.save(output_path, garbage=4, deflate=True)
        new_doc.close()
        new_doc = None
        doc.close()
        doc = None

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail="Organização concluída!",
            file_path=output_path,
            filename=f"{stem}_organizado.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if new_doc is not None:
            try:
                new_doc.close()
            except Exception:
                pass
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def extract_images_zip_worker(task_id, input_path, deduplicate=True, min_dim=8):
    doc = None
    zip_path = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=10, detail="Varrendo e extraindo imagens do documento...")

        doc = fitz.open(input_path)
        total_pages = len(doc)

        fd, zip_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd)

        img_counter = 0
        skipped_dupes = 0
        seen_xrefs = set()

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            for page_num in range(total_pages):
                page = doc[page_num]
                image_list = page.get_images()

                for img_info in image_list:
                    xref = img_info[0]
                    if deduplicate and xref in seen_xrefs:
                        skipped_dupes += 1
                        continue
                    seen_xrefs.add(xref)

                    img_dict = doc.extract_image(xref)
                    if not img_dict:
                        continue

                    w_im = img_dict.get("width", 0)
                    h_im = img_dict.get("height", 0)
                    if min_dim > 0 and (w_im < min_dim or h_im < min_dim):
                        continue

                    img_counter += 1
                    ext = img_dict["ext"]
                    filename = f"{stem}_img_{img_counter:03d}_pag{page_num + 1}_{w_im}x{h_im}.{ext}"
                    zipf.writestr(filename, img_dict["image"])

                pct = 10 + int(((page_num + 1) / max(1, total_pages)) * 85)
                update_task(task_id, progress=pct, detail=f"Analisando página {page_num + 1}/{total_pages} ({img_counter} imagens)...")

        doc.close()
        doc = None

        if img_counter == 0:
            safe_remove(zip_path)
            zip_path = None
            raise ValueError("Nenhuma imagem embutida foi encontrada neste documento PDF.")

        dupe_note = f" ({skipped_dupes} cópias repetidas ignoradas)" if skipped_dupes > 0 else ""
        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Concluído! {img_counter} imagem(ns) única(s) extraída(s){dupe_note}.",
            file_path=zip_path,
            filename=f"{stem}_imagens.zip",
            stats={"extracted": img_counter, "duplicates_skipped": skipped_dupes},
        )
    except Exception as e:
        if zip_path:
            safe_remove(zip_path)
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def stamp_worker(
    task_id,
    input_path,
    stamp_type,
    stamp_text,
    img_bytes,
    page_mode="single",
    page_num=0,
    x_pct=65.0,
    y_pct=80.0,
    w_pct=26.0,
    h_pct=10.0,
    color_hex="#dc2626",
    include_date=False,
):
    doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=20, detail="Aplicando assinatura / carimbo no documento...")

        doc = fitz.open(input_path)
        total_pages = len(doc)
        if total_pages == 0:
            raise ValueError("Documento PDF vazio.")

        if page_mode == "all":
            target_pages = list(range(total_pages))
        elif page_mode == "last":
            target_pages = [total_pages - 1]
        elif page_mode == "first":
            target_pages = [0]
        else:
            clamped = max(0, min(total_pages - 1, page_num))
            target_pages = [clamped]

        rgb = hex_to_rgb(color_hex)
        fill_tint = (
            min(1.0, rgb[0] * 0.12 + 0.88),
            min(1.0, rgb[1] * 0.12 + 0.88),
            min(1.0, rgb[2] * 0.12 + 0.88),
        )
        date_str = datetime.now().strftime("%d/%m/%Y %H:%M") if include_date else ""

        for idx, p_idx in enumerate(target_pages):
            page = doc[p_idx]
            pw, ph = page.rect.width, page.rect.height

            x = (x_pct / 100.0) * pw
            y = (y_pct / 100.0) * ph
            w = max(36.0, (w_pct / 100.0) * pw)
            h = max(20.0, (h_pct / 100.0) * ph)
            r = fitz.Rect(x, y, min(pw, x + w), min(ph, y + h))

            if stamp_type == "text":
                page.draw_rect(r, color=rgb, width=2.2, fill=fill_tint, fill_opacity=0.88)
                inner_pad = fitz.Rect(r.x0 + 3, r.y0 + 3, r.x1 - 3, r.y1 - 3)
                page.draw_rect(inner_pad, color=rgb, width=0.7)

                if date_str:
                    top_r = fitz.Rect(r.x0 + 4, r.y0 + 5, r.x1 - 4, r.y0 + r.height * 0.65)
                    bot_r = fitz.Rect(r.x0 + 4, r.y0 + r.height * 0.62, r.x1 - 4, r.y1 - 3)
                    fs_main = max(9, min(18, int(r.height * 0.32)))
                    page.insert_textbox(top_r, stamp_text, fontsize=fs_main, fontname="helv", color=rgb, align=fitz.TEXT_ALIGN_CENTER)
                    page.insert_textbox(bot_r, date_str, fontsize=max(7, int(fs_main * 0.62)), fontname="helv", color=rgb, align=fitz.TEXT_ALIGN_CENTER)
                else:
                    fs_main = max(10, min(22, int(r.height * 0.42)))
                    text_r = fitz.Rect(r.x0 + 4, r.y0 + max(2, (r.height - fs_main * 1.35) / 2), r.x1 - 4, r.y1 - 2)
                    page.insert_textbox(text_r, stamp_text, fontsize=fs_main, fontname="helv", color=rgb, align=fitz.TEXT_ALIGN_CENTER)

            elif stamp_type in ("image", "draw") and img_bytes:
                if date_str:
                    sig_r = fitz.Rect(r.x0, r.y0, r.x1, r.y1 - 12)
                    dt_r = fitz.Rect(r.x0, r.y1 - 12, r.x1, r.y1 + 2)
                    page.insert_image(sig_r, stream=img_bytes, keep_proportion=True)
                    page.insert_textbox(dt_r, f"Assinado em {date_str}", fontsize=7.5, fontname="helv", color=(0.25, 0.3, 0.4), align=fitz.TEXT_ALIGN_CENTER)
                else:
                    page.insert_image(r, stream=img_bytes, keep_proportion=True)

            pct = 20 + int(((idx + 1) / len(target_pages)) * 70)
            update_task(task_id, progress=pct)

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        doc.save(output_path, garbage=4, deflate=True)
        doc.close()
        doc = None

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail=f"Assinatura/Carimbo aplicado em {len(target_pages)} página(s)!",
            file_path=output_path,
            filename=f"{stem}_assinado.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


def edit_pdf_worker(task_id, input_path, edits):
    doc = None
    new_doc = None
    try:
        stem = get_task_stem(task_id, "documento")
        update_task(task_id, status="processing", progress=10, detail="Aplicando edições ao documento PDF...")

        doc = fitz.open(input_path)
        overlays = edits.get("overlays", [])
        page_ops = edits.get("page_ops", {})
        add_blanks = edits.get("add_blanks", [])
        add_page_numbers = edits.get("add_page_numbers", False)
        canvas_scale = float(edits.get("canvas_scale", 1.2)) or 1.2

        pages_with_redactions = set()
        total_overlays = len(overlays)

        # 1. Primeiro registra tarjas de redação definitiva (LGPD) para não apagar novos overlays inseridos por cima
        for item in overlays:
            if item.get("type") == "redact":
                p_num = int(item.get("page", 0))
                if 0 <= p_num < len(doc):
                    page = doc[p_num]
                    pw, ph = page.rect.width, page.rect.height
                    x = (float(item.get("x_pct", 0)) / 100.0) * pw
                    y = (float(item.get("y_pct", 0)) / 100.0) * ph
                    w = (float(item.get("w_pct", 20)) / 100.0) * pw
                    h = (float(item.get("h_pct", 8)) / 100.0) * ph
                    fill_rgb = hex_to_rgb(item.get("color", "#000000"))
                    page.add_redact_annot(fitz.Rect(x, y, x + w, y + h), fill=fill_rgb)
                    pages_with_redactions.add(p_num)

        for p_num in pages_with_redactions:
            redact_img_mode = getattr(fitz, "PDF_REDACT_IMAGE_PIXELS", 2)
            doc[p_num].apply_redactions(images=redact_img_mode)

        # 2. Aplicar demais elementos visuais (Textos, Imagens, Borrachas, Destaques, Desenhos, Formas, Setas)
        for idx, item in enumerate(overlays):
            o_type = item.get("type", "text")
            if o_type == "redact":
                continue

            p_num = int(item.get("page", 0))
            if 0 <= p_num < len(doc):
                page = doc[p_num]
                w_page, h_page = page.rect.width, page.rect.height

                x = (float(item.get("x_pct", 0)) / 100.0) * w_page
                y = (float(item.get("y_pct", 0)) / 100.0) * h_page
                w = max(8.0, (float(item.get("w_pct", 20)) / 100.0) * w_page)
                h = max(8.0, (float(item.get("h_pct", 10)) / 100.0) * h_page)
                rect = fitz.Rect(x, y, x + w, y + h)

                color_hex = item.get("color", "#000000")
                stroke_width = float(item.get("strokeWidth", 2.2)) / canvas_scale
                rgb = hex_to_rgb(color_hex)

                if o_type == "text":
                    text = item.get("text", "")
                    raw_fs = float(item.get("fontSize", 16))
                    font_size = max(6.0, raw_fs / canvas_scale)
                    # Expande levemente altura do textbox para evitar corte da última linha no PyMuPDF
                    text_rect = fitz.Rect(rect.x0, rect.y0, rect.x1 + 4, rect.y1 + font_size * 1.4)
                    page.insert_textbox(text_rect, text, fontsize=font_size, fontname="helv", color=rgb, align=fitz.TEXT_ALIGN_LEFT)

                elif o_type == "whiteout":
                    page.draw_rect(rect, color=(1, 1, 1), fill=(1, 1, 1))

                elif o_type == "highlight":
                    hl_rgb = hex_to_rgb(item.get("color", "#eab308"))
                    page.draw_rect(rect, color=None, fill=hl_rgb, fill_opacity=0.38)

                elif o_type == "image":
                    img_data = item.get("image_data", "")
                    if img_data and "," in img_data:
                        img_b64 = img_data.split(",", 1)[1]
                        img_bytes = base64.b64decode(img_b64)
                        page.insert_image(rect, stream=img_bytes, keep_proportion=True)

                elif o_type == "draw":
                    pts = item.get("points", [])
                    if len(pts) > 1:
                        fitz_pts = [fitz.Point((p[0] / 100.0) * w_page, (p[1] / 100.0) * h_page) for p in pts]
                        page.draw_polyline(fitz_pts, color=rgb, width=max(1.2, stroke_width))

                elif o_type == "shape":
                    kind = item.get("shapeKind", "rect")
                    if kind == "rect":
                        page.draw_rect(rect, color=rgb, width=max(1.5, stroke_width))
                    elif kind == "circle":
                        page.draw_oval(rect, color=rgb, width=max(1.5, stroke_width))

                elif o_type == "arrow":
                    p1 = fitz.Point(x, y + h / 2.0)
                    p2 = fitz.Point(x + w, y + h / 2.0)
                    head_len = min(12.0, max(6.0, w * 0.18))
                    head_half = min(7.0, max(4.0, h * 0.35))
                    page.draw_line(p1, p2, color=rgb, width=max(1.8, stroke_width))
                    p_top = fitz.Point(x + w - head_len, y + h / 2.0 - head_half)
                    p_bot = fitz.Point(x + w - head_len, y + h / 2.0 + head_half)
                    page.draw_line(p2, p_top, color=rgb, width=max(1.8, stroke_width))
                    page.draw_line(p2, p_bot, color=rgb, width=max(1.8, stroke_width))

            update_task(task_id, progress=15 + int(((idx + 1) / max(1, total_overlays)) * 45))

        # 3. Aplicar rotações de página preservando eventual /Rotate intrínseco do PDF
        for p_str, op in page_ops.items():
            p_num = int(p_str)
            if 0 <= p_num < len(doc):
                rot = int(op.get("rotate", 0)) % 360
                if rot:
                    orig_rot = doc[p_num].rotation or 0
                    doc[p_num].set_rotation((orig_rot + rot) % 360)

        # 4. Montar novo documento filtrando páginas excluídas e inserindo páginas em branco
        blank_counts = {}
        for p_b in add_blanks:
            blank_counts[int(p_b)] = blank_counts.get(int(p_b), 0) + 1

        new_doc = fitz.open()
        for p_num in range(len(doc)):
            p_str = str(p_num)
            if page_ops.get(p_str, {}).get("deleted", False):
                continue

            new_doc.insert_pdf(doc, from_page=p_num, to_page=p_num)

            for _ in range(blank_counts.get(p_num, 0)):
                new_doc.new_page(width=doc[p_num].rect.width, height=doc[p_num].rect.height)

        if len(new_doc) == 0:
            raise ValueError("Todas as páginas foram marcadas para exclusão. Mantenha ao menos 1 página.")

        # 5. Numeração de páginas no rodapé se solicitado
        if add_page_numbers:
            total_final_pages = len(new_doc)
            for i in range(total_final_pages):
                page = new_doc[i]
                r_p = page.rect
                footer_text = f"Página {i + 1} de {total_final_pages}"
                footer_rect = fitz.Rect(0, r_p.height - 28, r_p.width, r_p.height - 8)
                page.insert_textbox(footer_rect, footer_text, fontsize=9, fontname="helv", color=(0.35, 0.4, 0.48), align=fitz.TEXT_ALIGN_CENTER)

        fd, output_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        new_doc.save(output_path, garbage=4, deflate=True)
        new_doc.close()
        new_doc = None
        doc.close()
        doc = None

        update_task(
            task_id,
            progress=100,
            status="completed",
            detail="Edição do PDF concluída com sucesso!",
            file_path=output_path,
            filename=f"{stem}_editado.pdf",
        )
    except Exception as e:
        update_task(task_id, status="error", error_msg=str(e), detail=f"Erro: {e}")
    finally:
        if new_doc is not None:
            try:
                new_doc.close()
            except Exception:
                pass
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
        safe_remove(input_path)


# ==============================================================================
# ROTAS HTTP DA API
# ==============================================================================

def _require_uploaded_file(field="file"):
    if field not in request.files:
        return None, (jsonify({"error": "Nenhum arquivo enviado."}), 400)
    f = request.files[field]
    if not f or f.filename == "":
        return None, (jsonify({"error": "Nenhum arquivo selecionado."}), 400)
    return f, None


def _parse_compress_options():
    return {
        "level": request.form.get("level", "recommended"),
        "dpi": parse_int_param("dpi", 150),
        "quality": parse_int_param("quality", 68),
        "max_dimension": parse_int_param("max_dimension", 1600),
        "grayscale": parse_bool_param("grayscale", False),
        "bw_mode": parse_bool_param("bw_mode", False),
        "strip_metadata": parse_bool_param("strip_metadata", True),
        "linearize": parse_bool_param("linearize", False),
        "target_size_kb": parse_float_param("target_size_kb", 0.0),
        "allow_target_grayscale": parse_bool_param("allow_target_grayscale", True),
    }


@app.route("/compress/analyze", methods=["POST"])
def compress_analyze():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    input_path = None
    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        report = analyze_pdf(input_path)
        return jsonify(report)
    except Exception as e:
        return jsonify({"error": f"Falha ao analisar PDF: {e}"}), 500
    finally:
        safe_remove(input_path)


@app.route("/compress", methods=["POST"])
def compress():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        opts = _parse_compress_options()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(compress_worker, task_id, input_path, **opts)
        return jsonify({"task_id": task_id, "message": "Compression started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/compress/batch", methods=["POST"])
def compress_batch():
    files = request.files.getlist("files[]") or request.files.getlist("files")
    if not files or not files[0].filename:
        return jsonify({"error": "Envie pelo menos um arquivo PDF para compressão em lote."}), 400
    if len(files) > 30:
        return jsonify({"error": "Máximo de 30 arquivos PDF por lote."}), 400

    try:
        opts = _parse_compress_options()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp()
        files_data = []
        for idx, f in enumerate(files):
            safe_name = os.path.basename(f.filename or f"doc_{idx + 1}.pdf")
            p = os.path.join(temp_dir, f"{idx:03d}_{safe_name}")
            f.save(p)
            files_data.append({"path": p, "name": safe_name})

        task_id = create_task(f"lote_{len(files_data)}_pdfs")
        executor.submit(compress_batch_worker, task_id, files_data, temp_dir, **opts)
        return jsonify({"task_id": task_id, "message": "Batch compression started"})
    except Exception as e:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        return jsonify({"error": str(e)}), 500


@app.route("/zip/create", methods=["POST"])
def zip_create():
    files = request.files.getlist("files[]") or request.files.getlist("files")
    if not files or not files[0].filename:
        return jsonify({"error": "Envie pelo menos um arquivo ou pasta para criar o ZIP."}), 400
    if len(files) > 1500:
        return jsonify({"error": "Máximo de 1.500 arquivos por pacote ZIP."}), 400

    try:
        rel_paths = json.loads(request.form.get("rel_paths", "[]"))
        if not isinstance(rel_paths, list):
            rel_paths = []
    except (TypeError, ValueError):
        rel_paths = []

    try:
        opts = {
            "archive_name": request.form.get("archive_name", "arquivos_suite_pro"),
            "algorithm": request.form.get("algorithm", "smart"),
            "compress_level": max(1, min(9, parse_int_param("compress_level", 9))),
            "precompress_pdfs": parse_bool_param("precompress_pdfs", True),
            "pdf_level": request.form.get("pdf_level", "recommended"),
            "optimize_images": parse_bool_param("optimize_images", False),
            "flatten": parse_bool_param("flatten", False),
            "ignore_junk": parse_bool_param("ignore_junk", True),
            "password": request.form.get("password", ""),
            "split_volume_mb": max(0.0, parse_float_param("split_volume_mb", 0.0)),
        }
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp(prefix="zip_in_")
        files_data = []
        for idx, f in enumerate(files):
            rel = rel_paths[idx] if idx < len(rel_paths) and rel_paths[idx] else (f.filename or f"arquivo_{idx + 1}")
            safe_base = os.path.basename(str(rel).replace("\\", "/")) or f"arquivo_{idx + 1}"
            safe_base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", safe_base)[:100]
            disk_path = os.path.join(temp_dir, f"{idx:05d}_{safe_base}")
            f.save(disk_path)
            files_data.append({"path": disk_path, "rel_path": rel})

        task_id = create_task(opts["archive_name"])
        executor.submit(zip_create_worker, task_id, files_data, temp_dir, opts)
        return jsonify({"task_id": task_id, "message": "ZIP creation started"})
    except Exception as e:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        return jsonify({"error": str(e)}), 500


@app.route("/zip/inspect", methods=["POST"])
def zip_inspect():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    zip_path = None
    try:
        fd, zip_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        file.save(zip_path)
        info = inspect_zip_archive(zip_path)
        return jsonify(info)
    except zipfile.BadZipFile:
        return jsonify({"error": "O arquivo enviado não é um pacote .ZIP válido."}), 400
    except Exception as e:
        return jsonify({"error": f"Falha ao inspecionar ZIP: {e}"}), 500
    finally:
        safe_remove(zip_path)


@app.route("/zip/extract-file", methods=["POST"])
def zip_extract_file():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    member = request.form.get("member", "")
    password = request.form.get("password", "")
    if not member:
        return jsonify({"error": "Informe o nome do arquivo interno a extrair."}), 400

    zip_path = None
    try:
        fd, zip_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        file.save(zip_path)
        data = extract_single_from_zip(zip_path, member, password=password)
        dl_name = os.path.basename(member.replace("\\", "/")) or "arquivo_extraido"
        return send_file(
            io.BytesIO(data),
            as_attachment=True,
            download_name=dl_name,
            mimetype="application/octet-stream",
        )
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except KeyError:
        return jsonify({"error": "Arquivo interno não encontrado no ZIP."}), 404
    except Exception as e:
        return jsonify({"error": f"Erro ao extrair arquivo: {e}"}), 500
    finally:
        safe_remove(zip_path)


@app.route("/zip/reoptimize", methods=["POST"])
def zip_reoptimize():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    opts = {
        "password": request.form.get("password", ""),
        "new_password": request.form.get("new_password", ""),
        "pdf_level": request.form.get("pdf_level", "recommended"),
        "optimize_images": parse_bool_param("optimize_images", True),
        "algorithm": request.form.get("algorithm", "smart"),
    }

    try:
        fd, zip_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        file.save(zip_path)
        task_id = create_task(file.filename)
        executor.submit(zip_reoptimize_worker, task_id, zip_path, opts)
        return jsonify({"task_id": task_id, "message": "ZIP re-optimization started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/zip/merge-pdfs", methods=["POST"])
def zip_merge_pdfs():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    password = request.form.get("password", "")
    try:
        fd, zip_path = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        file.save(zip_path)
        task_id = create_task(file.filename)
        executor.submit(zip_merge_pdfs_worker, task_id, zip_path, password)
        return jsonify({"task_id": task_id, "message": "ZIP PDF merge started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/lgpd/scan", methods=["POST"])
def lgpd_scan():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        categories = json.loads(request.form.get("categories", '["cpf","cnpj","email","phone","cep","card","pix_uuid"]'))
        custom_terms = json.loads(request.form.get("custom_terms", "[]"))
    except (TypeError, ValueError):
        return jsonify({"error": "Parâmetros de busca LGPD inválidos."}), 400

    input_path = None
    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        result = scan_lgpd_sensitive_data(input_path, categories=categories, custom_terms=custom_terms)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": f"Falha na varredura LGPD: {e}"}), 500
    finally:
        safe_remove(input_path)


@app.route("/lgpd/redact", methods=["POST"])
def lgpd_redact():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        selections = json.loads(request.form.get("selections", "[]"))
        fill_hex = request.form.get("fill_color", "#000000")
        label_text = request.form.get("label_text", "").strip()[:30]
        scrub_metadata = parse_bool_param("scrub_metadata", True)
    except (TypeError, ValueError):
        return jsonify({"error": "Seleções LGPD inválidas."}), 400

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(lgpd_redact_worker, task_id, input_path, selections, fill_hex, label_text, scrub_metadata)
        return jsonify({"task_id": task_id, "message": "LGPD redaction started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/compare", methods=["POST"])
def compare_pdfs_route():
    file_a, err_a = _require_uploaded_file("file_a")
    if err_a:
        return jsonify({"error": "Envie o Documento A (Original)."}), 400
    file_b, err_b = _require_uploaded_file("file_b")
    if err_b:
        return jsonify({"error": "Envie o Documento B (Revisado)."}), 400

    try:
        fd_a, path_a = tempfile.mkstemp(suffix=".pdf")
        os.close(fd_a)
        file_a.save(path_a)

        fd_b, path_b = tempfile.mkstemp(suffix=".pdf")
        os.close(fd_b)
        file_b.save(path_b)

        task_id = create_task(f"diff_{file_a.filename}")
        executor.submit(compare_pdfs_worker, task_id, path_a, path_b, file_a.filename, file_b.filename)
        return jsonify({"task_id": task_id, "message": "Comparison started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/pipeline/run", methods=["POST"])
def pipeline_run():
    files = request.files.getlist("files[]") or request.files.getlist("files")
    if not files or not files[0].filename:
        return jsonify({"error": "Envie pelo menos um arquivo PDF para executar a receita."}), 400
    if len(files) > 50:
        return jsonify({"error": "Máximo de 50 PDFs por execução de receita."}), 400

    try:
        config = json.loads(request.form.get("config", "{}"))
    except (TypeError, ValueError):
        return jsonify({"error": "Configuração JSON da receita inválida."}), 400

    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp(prefix="pipe_in_")
        files_data = []
        for idx, f in enumerate(files):
            safe_name = os.path.basename(f.filename or f"doc_{idx + 1}.pdf")
            p = os.path.join(temp_dir, f"{idx:03d}_{safe_name}")
            f.save(p)
            files_data.append({"path": p, "name": safe_name})

        task_id = create_task(files_data[0]["name"])
        executor.submit(pipeline_worker, task_id, files_data, temp_dir, config)
        return jsonify({"task_id": task_id, "message": "Pipeline started"})
    except Exception as e:
        if temp_dir and os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        return jsonify({"error": str(e)}), 500


@app.route("/metadata/inspect", methods=["POST"])
def metadata_inspect():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    input_path = None
    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        return jsonify(inspect_pdf_metadata(input_path))
    except Exception as e:
        return jsonify({"error": f"Falha ao inspecionar metadados: {e}"}), 500
    finally:
        safe_remove(input_path)


@app.route("/metadata/update", methods=["POST"])
def metadata_update():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        fields = json.loads(request.form.get("fields", "{}"))
        clear_all = parse_bool_param("clear_all", False)
    except (TypeError, ValueError):
        return jsonify({"error": "Campos de metadados inválidos."}), 400

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(metadata_update_worker, task_id, input_path, fields, clear_all)
        return jsonify({"task_id": task_id, "message": "Metadata update started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/split", methods=["POST"])
def split_pdf():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        mode = request.form.get("mode", "range")
        start_page = parse_int_param("start", 1)
        end_page = parse_int_param("end", 0)
        num_parts = parse_int_param("parts", 2)
        ranges_str = request.form.get("ranges", "")
        merge_ranges = parse_bool_param("merge_ranges", False)
        every_n = parse_int_param("every_n", 1)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(split_worker, task_id, input_path, mode, start_page, end_page, num_parts, ranges_str, merge_ranges, every_n)
        return jsonify({"task_id": task_id, "message": "Split started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/merge", methods=["POST"])
def merge_pdfs():
    files = request.files.getlist("files[]") or request.files.getlist("files")
    if not files or len(files) < 2:
        return jsonify({"error": "Envie pelo menos 2 arquivos PDF para mesclar."}), 400

    try:
        temp_dir = tempfile.mkdtemp()
        files_data = []
        for idx, f in enumerate(files):
            safe_name = os.path.basename(f.filename or f"doc_{idx + 1}.pdf")
            p = os.path.join(temp_dir, f"{idx:03d}_{safe_name}")
            f.save(p)
            files_data.append({"path": p, "name": safe_name})

        task_id = create_task(files_data[0]["name"])
        executor.submit(merge_worker, task_id, files_data, temp_dir)
        return jsonify({"task_id": task_id, "message": "Merge started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/protect", methods=["POST"])
def protect_pdf():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    user_pwd = request.form.get("password", "").strip()
    owner_pwd = request.form.get("owner_password", "").strip()
    if not user_pwd:
        return jsonify({"error": "Informe uma senha para proteger o PDF."}), 400

    allow_print = parse_bool_param("allow_print", True)
    allow_copy = parse_bool_param("allow_copy", False)

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(protect_worker, task_id, input_path, user_pwd, owner_pwd, allow_print, allow_copy)
        return jsonify({"task_id": task_id, "message": "Protection started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/unlock", methods=["POST"])
def unlock_pdf():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    password = request.form.get("password", "")
    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(unlock_worker, task_id, input_path, password)
        return jsonify({"task_id": task_id, "message": "Unlock started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/watermark", methods=["POST"])
def watermark_pdf():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        wm_type = request.form.get("wm_type", "text")
        text = request.form.get("text", "CONFIDENCIAL").strip() or "CONFIDENCIAL"
        position = request.form.get("position", "diagonal")
        opacity = parse_float_param("opacity", 0.25)
        font_size = parse_int_param("font_size", 44)
        color_hex = request.form.get("color", "#1e40af")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    img_bytes = None
    if "wm_image" in request.files and request.files["wm_image"].filename:
        img_bytes = request.files["wm_image"].read()

    if wm_type == "image" and not img_bytes:
        return jsonify({"error": "Selecione uma imagem para usar como marca d'água."}), 400

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(watermark_worker, task_id, input_path, wm_type, text, img_bytes, position, opacity, font_size, color_hex)
        return jsonify({"task_id": task_id, "message": "Watermark started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/convert/html", methods=["POST"])
def convert_html():
    files = request.files.getlist("files[]")
    if not files and "file" in request.files:
        files = [request.files["file"]]
    if not files or files[0].filename == "":
        return jsonify({"error": "Nenhum arquivo HTML selecionado."}), 400
    if len(files) > 30:
        return jsonify({"error": "Máximo de 30 arquivos HTML por lote."}), 400

    try:
        files_data = []
        temp_dir = tempfile.mkdtemp()
        for idx, f in enumerate(files):
            safe_name = os.path.basename(f.filename)
            file_path = os.path.join(temp_dir, f"{idx}_{safe_name}")
            f.save(file_path)
            files_data.append({"path": file_path, "name": safe_name})

        task_id = create_task(files_data[0]["name"])
        executor.submit(convert_html_worker, task_id, files_data, temp_dir)
        return jsonify({"task_id": task_id, "message": "HTML conversion started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/convert/images-to-pdf", methods=["POST"])
def convert_images_to_pdf():
    files = request.files.getlist("files[]")
    if not files and "file" in request.files:
        files = [request.files["file"]]
    if not files or files[0].filename == "":
        return jsonify({"error": "Selecione pelo menos uma imagem."}), 400

    page_layout = request.form.get("layout", "fit")
    try:
        temp_dir = tempfile.mkdtemp()
        files_data = []
        for idx, f in enumerate(files):
            safe_name = os.path.basename(f.filename or f"img_{idx + 1}.png")
            file_path = os.path.join(temp_dir, f"{idx:03d}_{safe_name}")
            f.save(file_path)
            files_data.append({"path": file_path, "name": safe_name})

        task_id = create_task(files_data[0]["name"])
        executor.submit(convert_images_to_pdf_worker, task_id, files_data, page_layout, temp_dir)
        return jsonify({"task_id": task_id, "message": "Images to PDF started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/convert/<target_format>", methods=["POST"])
def convert_file(target_format):
    file, err = _require_uploaded_file("file")
    if err:
        return err

    orig_ext = os.path.splitext(file.filename)[1].lower() or ".pdf"

    try:
        fd, input_path = tempfile.mkstemp(suffix=orig_ext)
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)

        if target_format == "word":
            executor.submit(convert_to_word_worker, task_id, input_path)
        elif target_format == "excel":
            executor.submit(convert_to_excel_worker, task_id, input_path)
        elif target_format == "ppt":
            executor.submit(convert_to_ppt_worker, task_id, input_path)
        elif target_format == "txt":
            executor.submit(convert_to_txt_worker, task_id, input_path)
        elif target_format == "pdf-to-images":
            img_fmt = request.form.get("img_format", "png")
            dpi = parse_int_param("dpi", 150)
            executor.submit(convert_pdf_to_images_worker, task_id, input_path, img_fmt, dpi)
        elif target_format in ("office-to-pdf", "pdf"):
            executor.submit(convert_office_to_pdf_worker, task_id, input_path, orig_ext)
        else:
            safe_remove(input_path)
            return jsonify({"error": f"Formato de conversão '{target_format}' não reconhecido."}), 400

        return jsonify({"task_id": task_id, "message": f"Conversion to {target_format} started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/organize", methods=["POST"])
def organize_pdf():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        instructions = json.loads(request.form.get("instructions", "[]"))
    except (TypeError, ValueError):
        return jsonify({"error": "Parâmetro 'instructions' JSON inválido."}), 400

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(organize_worker, task_id, input_path, instructions)
        return jsonify({"task_id": task_id, "message": "Organization started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/extract-images-zip", methods=["POST"])
def extract_images_zip():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    deduplicate = parse_bool_param("deduplicate", True)
    min_dim = parse_int_param("min_dim", 8)

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(extract_images_zip_worker, task_id, input_path, deduplicate, min_dim)
        return jsonify({"task_id": task_id, "message": "Image extraction started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/stamp", methods=["POST"])
def stamp_pdf():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        stamp_type = request.form.get("stamp_type", "text")
        stamp_text = request.form.get("stamp_text", "APROVADO")
        page_mode = request.form.get("page_mode", "single")
        page_num = parse_int_param("page_num", 0)
        x_pct = parse_float_param("x_pct", 65.0)
        y_pct = parse_float_param("y_pct", 80.0)
        w_pct = parse_float_param("w_pct", 26.0)
        h_pct = parse_float_param("h_pct", 10.0)
        color_hex = request.form.get("color", "#dc2626")
        include_date = parse_bool_param("include_date", False)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    img_bytes = None
    if "stamp_file" in request.files and request.files["stamp_file"].filename:
        img_bytes = request.files["stamp_file"].read()

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(
            stamp_worker,
            task_id,
            input_path,
            stamp_type,
            stamp_text,
            img_bytes,
            page_mode,
            page_num,
            x_pct,
            y_pct,
            w_pct,
            h_pct,
            color_hex,
            include_date,
        )
        return jsonify({"task_id": task_id, "message": "Stamping started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/edit-pdf", methods=["POST"])
def edit_pdf():
    file, err = _require_uploaded_file("file")
    if err:
        return err

    try:
        edits = json.loads(request.form.get("edits", "{}"))
    except (TypeError, ValueError):
        return jsonify({"error": "Parâmetro 'edits' JSON inválido."}), 400

    try:
        fd, input_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        file.save(input_path)
        task_id = create_task(file.filename)
        executor.submit(edit_pdf_worker, task_id, input_path, edits)
        return jsonify({"task_id": task_id, "message": "PDF editing started"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/progress/<task_id>", methods=["GET"])
def get_progress(task_id):
    with tasks_lock:
        task = tasks.get(task_id)
        if not task:
            return jsonify({"error": "Tarefa não encontrada."}), 404
        # Não expor caminhos internos do sistema operacional no JSON público
        public_view = {
            k: v
            for k, v in task.items()
            if k not in ("file_path", "zip_path", "_internal_files")
        }
        return jsonify(public_view)


@app.route("/download/<task_id>", methods=["GET"])
def download(task_id):
    with tasks_lock:
        task = tasks.get(task_id)
        if not task:
            return jsonify({"error": "Tarefa não encontrada."}), 404
        task = dict(task)

    if task.get("status") != "completed":
        return jsonify({"error": "Tarefa ainda não concluída."}), 400

    file_index = request.args.get("index")
    internal_files = task.get("_internal_files") or task.get("files") or []

    if file_index == "zip":
        output_path = task.get("zip_path")
        filename = task.get("zip_name", "arquivos.zip")
        if not output_path or not os.path.exists(output_path):
            return jsonify({"error": "Arquivo ZIP indisponível."}), 404
    elif file_index is not None:
        try:
            idx = int(file_index)
            target_file = internal_files[idx]
            output_path = target_file["path"]
            filename = target_file["name"]
        except (ValueError, IndexError, KeyError, TypeError):
            return jsonify({"error": "Índice de arquivo inválido."}), 400
    else:
        output_path = task.get("file_path")
        filename = task.get("filename", "documento.pdf")

    if not output_path or not os.path.exists(output_path):
        return jsonify({"error": "Arquivo expirado ou não encontrado."}), 404

    ext = os.path.splitext(filename)[1].lower()
    mime_map = {
        ".zip": "application/zip",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".txt": "text/plain; charset=utf-8",
        ".pdf": "application/pdf",
    }
    mimetype = mime_map.get(ext, "application/octet-stream")

    return send_file(
        output_path,
        as_attachment=True,
        download_name=filename,
        mimetype=mimetype,
    )


@app.route("/status", methods=["GET"])
def status():
    active_engines = ["PyMuPDF"]
    if HAS_PIKEPDF:
        active_engines.append("pikepdf/QPDF")
    if GS_BIN:
        active_engines.append("Ghostscript")
    return jsonify({
        "status": "online",
        "engine": " + ".join(active_engines),
        "engines": {
            "pymupdf": True,
            "pikepdf": HAS_PIKEPDF,
            "ghostscript": bool(GS_BIN),
            "libreoffice": bool(SOFFICE_BIN),
            "windows_office_com": sys.platform == "win32",
            "zip_aes256": HAS_PYZIPPER,
            "routes_zip": True,
            "routes_v5": True,
        },
        "compressor": "Adaptive Multi-Engine v4.0",
        "routes_zip": True,
        "routes_v5": True,
        "version": "5.0",
    })


# === Servir Frontend Modular ===
@app.route("/", methods=["GET"])
@app.route("/index.html", methods=["GET"])
def serve_index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/css/<path:filename>", methods=["GET"])
def serve_css(filename):
    return send_from_directory(os.path.join(BASE_DIR, "css"), filename)


@app.route("/js/<path:filename>", methods=["GET"])
def serve_js(filename):
    return send_from_directory(os.path.join(BASE_DIR, "js"), filename)


@app.route("/tools/<path:filename>", methods=["GET"])
def serve_tools(filename):
    return send_from_directory(os.path.join(BASE_DIR, "tools"), filename)


if __name__ == "__main__":
    print("=" * 56)
    print("[INFO] PDF Suite Pro - Backend Python Iniciado")
    print("[INFO] VERSION 5.0 - Auto-Tarja LGPD + Comparador Diff + Pipelines + ZIP Pro")
    print("[INFO] Interface & API: http://127.0.0.1:5001")
    print("=" * 56)
    app.run(host="127.0.0.1", port=5001, debug=False, threaded=True)
