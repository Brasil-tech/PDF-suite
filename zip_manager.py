"""
Motor Avançado de Compactação e Gestão de Arquivos ZIP (Pastas & PDFs) — PDF Suite Pro v4.1

Recursos:
  1. Compactação recursiva de pastas e arquivos preservando estrutura de subpastas (ou modo achatado).
  2. Turbo ZIP para PDFs: pré-comprime automaticamente todos os PDFs da pasta usando `pdf_compressor.py` v4.0
     e opcionalmente otimiza imagens soltas (JPG/PNG/BMP/TIFF/WEBP) antes de empacotar no ZIP.
  3. Algoritmos inteligentes: DEFLATE nível 9 (100% compatível), LZMA Ultra, BZIP2, STORE e Auto por extensão.
  4. Limpeza automática de lixo de sistema (`Thumbs.db`, `desktop.ini`, `.DS_Store`, `~$*`, `__MACOSX`).
  5. Proteção por senha: AES-256 (via `pyzipper` ou `7z` se disponíveis) com fallback universal PKWARE ZipCrypto
     puro em Python (compatível com Windows Explorer, WinRAR, 7-Zip, macOS e Python `zipfile`).
  6. Divisão inteligente em pacotes ZIP independentes por tamanho máximo em MB (ex.: 5 MB / 10 MB / 25 MB).
  7. Inspeção completa de arquivos ZIP, extração de arquivo único, Re-otimização de ZIP existente
     e Extração+Mesclagem de todos os PDFs contidos no ZIP em um único PDF com sumário automático.
"""

import io
import os
import re
import secrets
import shutil
import struct
import subprocess
import tempfile
import time
import zipfile
import zlib

import fitz  # PyMuPDF
from PIL import Image

from pdf_compressor import compress_pdf_advanced

try:
    import pyzipper
    HAS_PYZIPPER = True
except ImportError:
    pyzipper = None
    HAS_PYZIPPER = False


def find_7zip():
    for name in ("7z", "7za"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ):
        if os.path.exists(candidate):
            return candidate
    return None


SEVENZIP_BIN = find_7zip()

# Extensões que já vêm comprimidas na origem (evita desperdiçar CPU no modo inteligente)
ALREADY_COMPRESSED_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".avif",
    ".mp4", ".mkv", ".avi", ".mov", ".mp3", ".aac", ".ogg", ".flac",
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".zst", ".br",
    ".woff", ".woff2",
}

IMAGE_OPTIMIZABLE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}

JUNK_BASENAMES = {"thumbs.db", "desktop.ini", ".ds_store", "icon\r"}
JUNK_DIR_SEGMENTS = {"__macosx", ".git", ".svn", "node_modules", "__pycache__"}

LANCZOS_FILTER = getattr(Image, "Resampling", Image).LANCZOS


# ==============================================================================
# UTILITÁRIOS DE SEGURANÇA DE CAMINHO (PROTEÇÃO CONTRA ZIP SLIP)
# ==============================================================================

def sanitize_arcname(raw_path, flatten=False, fallback="arquivo"):
    """Normaliza e blinda o caminho relativo dentro do ZIP contra traversal (`../`)."""
    if not raw_path:
        return fallback
    p = str(raw_path).replace("\\", "/").strip()
    # Remove letra de unidade Windows (ex: C:/)
    p = re.sub(r"^[A-Za-z]:", "", p)
    parts = []
    for seg in p.split("/"):
        seg = seg.strip().replace("\x00", "")
        if not seg or seg in (".", ".."):
            continue
        seg = re.sub(r'[<>:"|?*\x00-\x1f]+', "_", seg)
        if seg:
            parts.append(seg)
    if not parts:
        return fallback
    return parts[-1] if flatten else "/".join(parts)


def is_junk_path(arcname, skip_dev_dirs=True):
    parts = [p.lower() for p in arcname.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    base = parts[-1]
    if base in JUNK_BASENAMES or base.startswith("~$") or base.startswith("._"):
        return True
    if skip_dev_dirs:
        for seg in parts[:-1]:
            if seg in JUNK_DIR_SEGMENTS:
                return True
    return False


def deduplicate_arcname(arcname, used_lower_set):
    if arcname.lower() not in used_lower_set:
        used_lower_set.add(arcname.lower())
        return arcname
    folder, base = os.path.split(arcname)
    stem, ext = os.path.splitext(base)
    n = 2
    while True:
        cand_base = f"{stem}_{n}{ext}"
        cand = f"{folder}/{cand_base}" if folder else cand_base
        if cand.lower() not in used_lower_set:
            used_lower_set.add(cand.lower())
            return cand
        n += 1


# ==============================================================================
# CRIPTOGRAFIA UNIVERSAL PKWARE ZIPCRYPTO (PURO PYTHON — ZERO DEPENDÊNCIAS)
# ==============================================================================

def _build_crc32_table():
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (0xEDB88320 ^ (c >> 1)) if (c & 1) else (c >> 1)
        table.append(c & 0xFFFFFFFF)
    return tuple(table)


_CRC32_TABLE = _build_crc32_table()


def _zipcrypto_encrypt_stream(payload_bytes, crc32_val, password_bytes):
    """
    Criptografa um stream comprimido conforme especificação PKWARE APPNOTE 6.1 (Traditional Encryption).
    Compatível nativamente com Windows Explorer, 7-Zip, WinRAR, macOS e Python `zipfile`.
    """
    k0 = 0x12345678
    k1 = 0x23456789
    k2 = 0x34567890
    tbl = _CRC32_TABLE

    def update(b):
        nonlocal k0, k1, k2
        k0 = ((k0 >> 8) ^ tbl[(k0 ^ b) & 0xFF]) & 0xFFFFFFFF
        k1 = (((k1 + (k0 & 0xFF)) & 0xFFFFFFFF) * 134775813 + 1) & 0xFFFFFFFF
        k2 = ((k2 >> 8) ^ tbl[(k2 ^ ((k1 >> 24) & 0xFF)) & 0xFF]) & 0xFFFFFFFF

    for pb in password_bytes:
        update(pb)

    # Cabeçalho de 12 bytes: 11 bytes aleatórios + byte alto do CRC32 original
    header = secrets.token_bytes(11) + bytes([(crc32_val >> 24) & 0xFF])
    out = bytearray(12 + len(payload_bytes))

    pos = 0
    for src in (header, payload_bytes):
        for b in src:
            temp = (k2 | 2) & 0xFFFF
            key_byte = ((temp * (temp ^ 1)) >> 8) & 0xFF
            update(b)
            out[pos] = b ^ key_byte
            pos += 1

    return bytes(out)


def _dos_datetime():
    lt = time.localtime()
    dos_time = ((lt.tm_hour & 0x1F) << 11) | ((lt.tm_min & 0x3F) << 5) | ((lt.tm_sec // 2) & 0x1F)
    dos_date = ((max(1980, lt.tm_year) - 1980) << 9) | ((lt.tm_mon & 0x0F) << 5) | (lt.tm_mday & 0x1F)
    return dos_time, dos_date


def _write_encrypted_zip_pure(entries, output_path, password, compress_level=9):
    """
    Escreve um arquivo .ZIP com criptografia PKWARE ZipCrypto padrão (100% puro Python).
    entries: [{"arcname": str, "path": str, "method": int}]
    """
    pwd_bytes = password.encode("utf-8")
    dos_time, dos_date = _dos_datetime()
    central_records = []

    with open(output_path, "wb") as fp:
        for entry in entries:
            arcname = entry["arcname"]
            name_bytes = arcname.encode("utf-8")
            method = entry.get("method", zipfile.ZIP_DEFLATED)
            if method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                method = zipfile.ZIP_DEFLATED

            with open(entry["path"], "rb") as src_f:
                raw_data = src_f.read()

            uncomp_size = len(raw_data)
            crc = zlib.crc32(raw_data) & 0xFFFFFFFF

            if method == zipfile.ZIP_DEFLATED and uncomp_size > 0:
                co = zlib.compressobj(compress_level, zlib.DEFLATED, -zlib.MAX_WBITS)
                comp_payload = co.compress(raw_data) + co.flush()
                if len(comp_payload) >= uncomp_size:
                    method = zipfile.ZIP_STORED
                    comp_payload = raw_data
            else:
                method = zipfile.ZIP_STORED
                comp_payload = raw_data

            enc_payload = _zipcrypto_encrypt_stream(comp_payload, crc, pwd_bytes)
            comp_size = len(enc_payload)
            flags = 0x0801  # Bit 0 (Encrypted) + Bit 11 (UTF-8 filename)
            version_needed = 20
            local_offset = fp.tell()

            local_hdr = struct.pack(
                "<4sHHHHHIIIHH",
                b"PK\x03\x04",
                version_needed,
                flags,
                method,
                dos_time,
                dos_date,
                crc,
                comp_size,
                uncomp_size,
                len(name_bytes),
                0,
            )
            fp.write(local_hdr)
            fp.write(name_bytes)
            fp.write(enc_payload)

            central_hdr = struct.pack(
                "<4sHHHHHHIIIHHHHHII",
                b"PK\x01\x02",
                20,
                version_needed,
                flags,
                method,
                dos_time,
                dos_date,
                crc,
                comp_size,
                uncomp_size,
                len(name_bytes),
                0,
                0,
                0,
                0,
                0,
                local_offset,
            )
            central_records.append(central_hdr + name_bytes)

        cd_offset = fp.tell()
        cd_size = 0
        for rec in central_records:
            fp.write(rec)
            cd_size += len(rec)

        count = len(central_records)
        eocd = struct.pack(
            "<4sHHHHIIH",
            b"PK\x05\x06",
            0,
            0,
            count,
            count,
            cd_size,
            cd_offset,
            0,
        )
        fp.write(eocd)


# ==============================================================================
# PRÉ-OTIMIZAÇÃO DE IMAGENS SOLTAS (OPCIONAL NO MODO TURBO)
# ==============================================================================

def _optimize_standalone_image(src_path, dst_path, quality=80, max_dim=2200):
    try:
        orig_size = os.path.getsize(src_path)
        if orig_size < 16384:
            return src_path, False

        ext = os.path.splitext(src_path)[1].lower()
        with Image.open(src_path) as im:
            w, h = im.size
            resized = False
            if max_dim > 0 and (w > max_dim or h > max_dim):
                ratio = min(max_dim / w, max_dim / h)
                im = im.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), resample=LANCZOS_FILTER)
                resized = True

            has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
            buf = io.BytesIO()
            if ext in (".jpg", ".jpeg") or (not has_alpha and ext in (".bmp", ".tif", ".tiff")):
                rgb = im.convert("RGB")
                rgb.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True, subsampling="4:2:0")
            elif ext == ".png":
                im.save(buf, format="PNG", optimize=True)
            elif ext == ".webp":
                im.save(buf, format="WEBP", quality=quality, method=6)
            else:
                return src_path, False

            new_bytes = buf.getvalue()
            if len(new_bytes) < orig_size and (resized or len(new_bytes) < orig_size * 0.96):
                with open(dst_path, "wb") as f_out:
                    f_out.write(new_bytes)
                return dst_path, True
    except Exception:
        pass
    return src_path, False


# ==============================================================================
# EMPACOTADOR PRINCIPAL DE ZIP (ESTANDARIZADO, AES-256 / ZIPCRYPTO, VOLUMES)
# ==============================================================================

def _resolve_zip_method(algorithm, arcname, already_preoptimized=False):
    ext = os.path.splitext(arcname)[1].lower()
    if algorithm == "store":
        return zipfile.ZIP_STORED
    if algorithm == "lzma":
        return zipfile.ZIP_LZMA
    if algorithm == "bzip2":
        return zipfile.ZIP_BZIP2
    if algorithm == "smart":
        if ext in ALREADY_COMPRESSED_EXTS:
            return zipfile.ZIP_STORED
        return zipfile.ZIP_DEFLATED
    # default: deflate
    return zipfile.ZIP_DEFLATED


def _write_single_zip_archive(entries, output_path, algorithm="deflate", compress_level=9, password=""):
    """
    Escreve um único arquivo .ZIP escolhendo automaticamente o melhor backend de escrita:
      - Com senha: `pyzipper` (AES-256) -> Fallback PKWARE ZipCrypto puro Python.
      - Sem senha: `zipfile.ZipFile` nativo com `ZIP_DEFLATED` / `ZIP_LZMA` / `ZIP_BZIP2` / `ZIP_STORED`.
    Retorna a descrição do método de criptografia/compressão aplicado.
    """
    if password:
        if HAS_PYZIPPER:
            comp_const = pyzipper.ZIP_STORED if algorithm == "store" else pyzipper.ZIP_DEFLATED
            with pyzipper.AESZipFile(
                output_path,
                "w",
                compression=comp_const,
                encryption=pyzipper.WZ_AES,
                compresslevel=compress_level if comp_const == pyzipper.ZIP_DEFLATED else None,
            ) as zf:
                zf.setpassword(password.encode("utf-8"))
                for entry in entries:
                    zf.write(entry["path"], entry["arcname"])
            return "ZIP AES-256 (pyzipper)"

        # Fallback universal puro Python (abre no Windows Explorer, WinRAR, 7-Zip, macOS)
        _write_encrypted_zip_pure(entries, output_path, password, compress_level=compress_level)
        return "ZIP Protegido com Senha (ZipCrypto Padrão)"

    # Sem senha: usa zipfile padrão do Python com máxima compatibilidade e compresslevel=9
    with zipfile.ZipFile(output_path, "w", allowZip64=True) as zf:
        for entry in entries:
            method = entry.get("method", zipfile.ZIP_DEFLATED)
            if method == zipfile.ZIP_DEFLATED:
                zf.write(entry["path"], entry["arcname"], compress_type=method, compresslevel=compress_level)
            elif method == zipfile.ZIP_BZIP2:
                zf.write(entry["path"], entry["arcname"], compress_type=method, compresslevel=compress_level)
            else:
                zf.write(entry["path"], entry["arcname"], compress_type=method)

    algo_labels = {
        "deflate": f"ZIP DEFLATE Nível {compress_level}",
        "smart": f"ZIP Inteligente (Auto Nível {compress_level})",
        "lzma": "ZIP Ultra (LZMA)",
        "bzip2": "ZIP BZIP2",
        "store": "ZIP Rápido (Sem Recompressão)",
    }
    return algo_labels.get(algorithm, "ZIP DEFLATE")


def create_smart_zip_archive(
    files_data,
    output_dir,
    archive_name="arquivos_suite_pro",
    algorithm="smart",
    compress_level=9,
    precompress_pdfs=True,
    pdf_level="recommended",
    optimize_images=False,
    flatten=False,
    ignore_junk=True,
    password="",
    split_volume_mb=0.0,
    gs_bin=None,
    progress_callback=None,
):
    """
    Cria um ou mais arquivos `.zip` (se `split_volume_mb > 0`) a partir de `files_data`:
      files_data = [{"path": str, "rel_path": str}]
    Retorna:
      {
        "outputs": [{"name": str, "path": str, "size": int, "files_count": int}],
        "stats": {...}
      }
    """
    work_opt_dir = tempfile.mkdtemp(prefix="zip_opt_")
    try:
        orig_total_bytes = 0
        prepared_entries = []
        used_names = set()
        skipped_junk = 0
        pdfs_optimized = 0
        pdfs_saved_bytes = 0
        imgs_optimized = 0

        # 1. Filtragem, sanitização de caminhos e cálculo de tamanho original
        valid_items = []
        for item in files_data:
            src_path = item["path"]
            if not os.path.exists(src_path):
                continue
            arc = sanitize_arcname(item.get("rel_path") or os.path.basename(src_path), flatten=flatten)
            if ignore_junk and is_junk_path(arc):
                skipped_junk += 1
                continue
            arc = deduplicate_arcname(arc, used_names)
            fsize = os.path.getsize(src_path)
            orig_total_bytes += fsize
            valid_items.append({"path": src_path, "arcname": arc, "orig_size": fsize})

        if not valid_items:
            raise ValueError("Nenhum arquivo válido restou após a filtragem para compactar no ZIP.")

        total_count = len(valid_items)

        # 2. Fase de Pré-Otimização Turbo (PDFs via v4.0 + Imagens soltas opcionais)
        for idx, item in enumerate(valid_items):
            src_path = item["path"]
            arcname = item["arcname"]
            ext = os.path.splitext(arcname)[1].lower()
            final_src = src_path
            pre_opt = False

            pct = 5 + int(((idx + 1) / total_count) * 65)

            if precompress_pdfs and ext == ".pdf" and item["orig_size"] > 2048:
                if progress_callback:
                    progress_callback(pct, f"Turbo PDF [{idx + 1}/{total_count}]: otimizando {os.path.basename(arcname)}...")
                opt_pdf_path = os.path.join(work_opt_dir, f"opt_{idx:04d}.pdf")
                try:
                    st = compress_pdf_advanced(
                        input_path=src_path,
                        output_path=opt_pdf_path,
                        gs_bin=gs_bin,
                        level=pdf_level,
                        strip_metadata=True,
                        linearize=False,
                    )
                    if os.path.exists(opt_pdf_path) and os.path.getsize(opt_pdf_path) < item["orig_size"]:
                        final_src = opt_pdf_path
                        pre_opt = True
                        pdfs_optimized += 1
                        pdfs_saved_bytes += (item["orig_size"] - os.path.getsize(opt_pdf_path))
                except Exception as pdf_err:
                    print(f"[WARN] Turbo PDF pulado para {arcname}: {pdf_err}")

            elif optimize_images and ext in IMAGE_OPTIMIZABLE_EXTS and item["orig_size"] > 16384:
                if progress_callback:
                    progress_callback(pct, f"Otimizando imagem [{idx + 1}/{total_count}]: {os.path.basename(arcname)}...")
                opt_img_path = os.path.join(work_opt_dir, f"img_{idx:04d}{ext}")
                new_p, did_opt = _optimize_standalone_image(src_path, opt_img_path)
                if did_opt:
                    final_src = new_p
                    pre_opt = True
                    imgs_optimized += 1
            elif progress_callback and (idx % 10 == 0 or idx == total_count - 1):
                progress_callback(pct, f"Preparando arquivo {idx + 1}/{total_count}: {os.path.basename(arcname)}...")

            method = _resolve_zip_method(algorithm, arcname, already_preoptimized=pre_opt)
            prepared_entries.append({
                "arcname": arcname,
                "path": final_src,
                "size": os.path.getsize(final_src),
                "method": method,
            })

        # 3. Empacotamento: ZIP Único ou Divisão em Pacotes ZIP Independentes por MB
        clean_base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (archive_name or "arquivos_suite_pro").strip())
        if clean_base.lower().endswith(".zip"):
            clean_base = clean_base[:-4]
        clean_base = clean_base.strip(" ._") or "arquivos_suite_pro"

        outputs = []
        engine_label = ""
        split_limit_bytes = int(split_volume_mb * 1024 * 1024) if (split_volume_mb and split_volume_mb > 0) else 0

        if split_limit_bytes > 0:
            # Agrupamento inteligente (Bin-Packing em ordem preservada) em ZIPs independentes
            # Reserva ~12% de margem para cabeçalhos ZIP e aplica fator de compressão estimado
            effective_budget = max(256 * 1024, int(split_limit_bytes * 0.96))
            buckets = []
            current_bucket = []
            current_est = 0

            for entry in prepared_entries:
                # Se um único arquivo já supera o teto, ele vai em seu próprio volume dedicado
                if current_bucket and (current_est + entry["size"] > effective_budget):
                    buckets.append(current_bucket)
                    current_bucket = []
                    current_est = 0
                current_bucket.append(entry)
                current_est += entry["size"]
            if current_bucket:
                buckets.append(current_bucket)

            for b_idx, bucket in enumerate(buckets):
                if progress_callback:
                    pct = 74 + int(((b_idx + 1) / len(buckets)) * 22)
                    progress_callback(pct, f"Gerando pacote ZIP independente {b_idx + 1}/{len(buckets)}...")
                out_name = f"{clean_base}.zip" if len(buckets) == 1 else f"{clean_base}_parte{b_idx + 1}.zip"
                out_path = os.path.join(output_dir, f"vol_{b_idx + 1}_{out_name}")
                engine_label = _write_single_zip_archive(
                    bucket,
                    out_path,
                    algorithm=algorithm,
                    compress_level=compress_level,
                    password=password,
                )
                outputs.append({
                    "name": out_name,
                    "path": out_path,
                    "size": os.path.getsize(out_path),
                    "files_count": len(bucket),
                })
        else:
            if progress_callback:
                progress_callback(80, f"Compactando {len(prepared_entries)} arquivo(s) no pacote .ZIP...")
            out_name = f"{clean_base}.zip"
            out_path = os.path.join(output_dir, out_name)
            engine_label = _write_single_zip_archive(
                prepared_entries,
                out_path,
                algorithm=algorithm,
                compress_level=compress_level,
                password=password,
            )
            outputs.append({
                "name": out_name,
                "path": out_path,
                "size": os.path.getsize(out_path),
                "files_count": len(prepared_entries),
            })

        final_total_bytes = sum(o["size"] for o in outputs)
        saved_bytes = max(0, orig_total_bytes - final_total_bytes)
        saved_percent = round((saved_bytes / orig_total_bytes * 100), 1) if orig_total_bytes > 0 else 0

        if pdfs_optimized > 0:
            engine_label = f"{engine_label} + Turbo PDF v4.0"

        return {
            "outputs": outputs,
            "stats": {
                "orig_size": orig_total_bytes,
                "final_size": final_total_bytes,
                "saved_bytes": saved_bytes,
                "saved_percent": saved_percent,
                "files_packed": len(prepared_entries),
                "skipped_junk": skipped_junk,
                "pdfs_optimized": pdfs_optimized,
                "pdfs_saved_bytes": pdfs_saved_bytes,
                "images_optimized": imgs_optimized,
                "volumes_count": len(outputs),
                "encrypted": bool(password),
                "engine": engine_label,
            },
        }
    finally:
        if os.path.exists(work_opt_dir):
            shutil.rmtree(work_opt_dir, ignore_errors=True)


# ==============================================================================
# INSPEÇÃO, EXTRAÇÃO INDIVIDUAL, RE-OTIMIZAÇÃO E MESCLAGEM DE PDFs DE UM ZIP
# ==============================================================================

def inspect_zip_archive(zip_path):
    """Lê a árvore interna completa de um arquivo .ZIP sem extrair em disco."""
    entries = []
    total_uncomp = 0
    total_comp = 0
    pdf_count = 0
    has_encrypted = False

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            safe_name = sanitize_arcname(info.filename, flatten=False)
            is_enc = bool(info.flag_bits & 0x1)
            if is_enc:
                has_encrypted = True
            is_pdf = safe_name.lower().endswith(".pdf")
            if is_pdf:
                pdf_count += 1
            total_uncomp += info.file_size
            total_comp += info.compress_size
            entries.append({
                "raw_name": info.filename,
                "name": safe_name,
                "size": info.file_size,
                "compressed_size": info.compress_size,
                "is_pdf": is_pdf,
                "encrypted": is_enc,
                "compress_type": info.compress_type,
            })

    return {
        "zip_size": os.path.getsize(zip_path),
        "total_files": len(entries),
        "pdf_count": pdf_count,
        "total_uncompressed": total_uncomp,
        "total_compressed": total_comp,
        "encrypted": has_encrypted,
        "entries": entries,
    }


def extract_single_from_zip(zip_path, member_name, password=""):
    """Extrai os bytes de um único arquivo de dentro do ZIP (suporta senha AES ou ZipCrypto)."""
    pwd = password.encode("utf-8") if password else None

    if HAS_PYZIPPER:
        try:
            with pyzipper.AESZipFile(zip_path, "r") as zf:
                return zf.read(member_name, pwd=pwd)
        except Exception:
            pass

    with zipfile.ZipFile(zip_path, "r") as zf:
        try:
            return zf.read(member_name, pwd=pwd)
        except RuntimeError as e:
            msg = str(e).lower()
            if "password" in msg or "encrypted" in msg or "bad" in msg:
                raise ValueError("Senha incorreta ou ausente para abrir este arquivo ZIP.")
            raise


def reoptimize_existing_zip(
    zip_path,
    output_path,
    password="",
    new_password="",
    pdf_level="recommended",
    optimize_images=True,
    algorithm="smart",
    gs_bin=None,
    progress_callback=None,
):
    """
    Descompacta um ZIP existente, otimiza todos os PDFs (motor v4.0) e imagens,
    remove arquivos lixo e gera um novo ZIP preservando toda a estrutura de pastas!
    """
    extract_dir = tempfile.mkdtemp(prefix="rezip_src_")
    out_dir = tempfile.mkdtemp(prefix="rezip_out_")
    try:
        orig_zip_size = os.path.getsize(zip_path)
        pwd_bytes = password.encode("utf-8") if password else None
        extracted_files = []

        if progress_callback:
            progress_callback(8, "Lendo e descompactando ZIP original...")

        opener = pyzipper.AESZipFile if HAS_PYZIPPER else zipfile.ZipFile
        with opener(zip_path, "r") as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            for idx, info in enumerate(infos):
                safe_rel = sanitize_arcname(info.filename, flatten=False)
                if is_junk_path(safe_rel):
                    continue
                try:
                    data = zf.read(info.filename, pwd=pwd_bytes)
                except RuntimeError:
                    raise ValueError("Senha incorreta ou algoritmo de criptografia não suportado para abrir o ZIP.")
                dst_file = os.path.join(extract_dir, f"f_{idx:04d}_{os.path.basename(safe_rel)}")
                with open(dst_file, "wb") as fp:
                    fp.write(data)
                extracted_files.append({"path": dst_file, "rel_path": safe_rel})

        if not extracted_files:
            raise ValueError("O arquivo ZIP não contém arquivos válidos.")

        res = create_smart_zip_archive(
            files_data=extracted_files,
            output_dir=out_dir,
            archive_name="reotimizado",
            algorithm=algorithm,
            compress_level=9,
            precompress_pdfs=True,
            pdf_level=pdf_level,
            optimize_images=optimize_images,
            flatten=False,
            ignore_junk=True,
            password=new_password,
            split_volume_mb=0,
            gs_bin=gs_bin,
            progress_callback=progress_callback,
        )

        built_path = res["outputs"][0]["path"]
        shutil.copy2(built_path, output_path)
        final_zip_size = os.path.getsize(output_path)
        saved = max(0, orig_zip_size - final_zip_size)
        pct = round((saved / orig_zip_size * 100), 1) if orig_zip_size > 0 else 0

        stats = res["stats"]
        stats["orig_zip_size"] = orig_zip_size
        stats["final_size"] = final_zip_size
        stats["saved_bytes"] = saved
        stats["saved_percent"] = pct
        return stats
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)
        shutil.rmtree(out_dir, ignore_errors=True)


def merge_pdfs_inside_zip(zip_path, output_pdf_path, password="", progress_callback=None):
    """
    Extrai todos os PDFs de dentro de um arquivo ZIP (em ordem alfabética de pasta/nome)
    e gera um único PDF mesclado com sumário/marcadores automáticos!
    """
    pwd_bytes = password.encode("utf-8") if password else None
    merged_doc = None
    try:
        if progress_callback:
            progress_callback(10, "Localizando todos os PDFs dentro do arquivo ZIP...")

        opener = pyzipper.AESZipFile if HAS_PYZIPPER else zipfile.ZipFile
        pdf_blobs = []
        with opener(zip_path, "r") as zf:
            pdf_infos = [
                i for i in zf.infolist()
                if not i.is_dir() and i.filename.lower().endswith(".pdf") and not is_junk_path(i.filename)
            ]
            pdf_infos.sort(key=lambda x: sanitize_arcname(x.filename).lower())
            if not pdf_infos:
                raise ValueError("Nenhum arquivo PDF foi encontrado dentro deste ZIP.")

            for idx, info in enumerate(pdf_infos):
                try:
                    data = zf.read(info.filename, pwd=pwd_bytes)
                except RuntimeError:
                    raise ValueError("Senha incorreta para ler os PDFs dentro deste ZIP.")
                pdf_blobs.append((sanitize_arcname(info.filename), data))

        merged_doc = fitz.open()
        toc = []
        page_offset = 0
        merged_count = 0

        for idx, (arcname, raw_pdf) in enumerate(pdf_blobs):
            if progress_callback:
                pct = 20 + int(((idx + 1) / len(pdf_blobs)) * 70)
                progress_callback(pct, f"Mesclando {arcname} ({idx + 1}/{len(pdf_blobs)})...")
            src = None
            try:
                src = fitz.open(stream=raw_pdf, filetype="pdf")
                if len(src) > 0:
                    toc.append([1, os.path.splitext(arcname)[0], page_offset + 1])
                    for entry in src.get_toc():
                        toc.append([entry[0] + 1, entry[1], entry[2] + page_offset])
                    merged_doc.insert_pdf(src)
                    page_offset += len(src)
                    merged_count += 1
            except Exception as err:
                print(f"[WARN] Pulando PDF inválido no ZIP ({arcname}): {err}")
            finally:
                if src is not None:
                    src.close()

        if len(merged_doc) == 0:
            raise ValueError("Nenhum PDF válido pôde ser aberto a partir deste ZIP.")

        if len(toc) > 1:
            try:
                merged_doc.set_toc(toc)
            except Exception:
                pass

        merged_doc.save(output_pdf_path, garbage=4, deflate=True)
        total_pages = len(merged_doc)
        merged_doc.close()
        merged_doc = None

        return {
            "pdfs_merged": merged_count,
            "total_pages": total_pages,
            "final_size": os.path.getsize(output_pdf_path),
        }
    finally:
        if merged_doc is not None:
            try:
                merged_doc.close()
            except Exception:
                pass
