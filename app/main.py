import os, io, json, hashlib, tempfile
from datetime import datetime
from typing import Optional, List

from fastapi import FastAPI, Header, UploadFile, File, Form, Request, HTTPException
from fastapi.responses import JSONResponse
import httpx

import pytesseract
from pdf2image import convert_from_path
from pypdf import PdfReader
from pdfminer.high_level import extract_text as pdfminer_extract
from PIL import Image

import psycopg
from psycopg.rows import dict_row

import tiktoken
from openai import OpenAI
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

APP = FastAPI()

# --- env ---
DB_URL = os.environ["DATABASE_URL"]
AUTH_TOKEN = os.environ["KE_BEARER_TOKEN"]
OPENAI_KEY = os.environ.get("OPENAI_API_KEY")
DRIVE_SA_JSON = os.environ.get("GDRIVE_SA_JSON")  # raw JSON
OCR_LANGS = os.environ.get("OCR_LANGS", "eng")
# --- db ---
def db():
    return psycopg.connect(DB_URL, row_factory=dict_row)

def sha256_bytes(b: bytes) -> str:
    h = hashlib.sha256()
    h.update(b)
    return h.hexdigest()

def extract_text_from_pdf_bytes(data: bytes) -> str:
    text = ""
    try:
        reader = PdfReader(io.BytesIO(data))
        txt = [page.extract_text() or "" for page in reader.pages]
        text = "\n".join(txt).strip()
    except Exception:
        pass

    if not text.strip():
        try:
            with tempfile.NamedTemporaryFile(suffix=".pdf") as tf:
                tf.write(data); tf.flush()
                text = pdfminer_extract(tf.name) or ""
        except Exception:
            pass

    if not text.strip():
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tf:
            tf.write(data); tf.flush()
            images = convert_from_path(tf.name, dpi=200)
        ocr_txt = [pytesseract.image_to_string(im, lang=OCR_LANGS) for im in images]
        text = "\n".join(ocr_txt)

    return text.strip()

def ocr_image_bytes(data: bytes) -> str:
    im = Image.open(io.BytesIO(data))
    return pytesseract.image_to_string(im, lang=OCR_LANGS).strip()
  def chunk_text(text: str, target_tokens=1200):
    enc = tiktoken.get_encoding("cl100k_base")
    toks = enc.encode(text)
    out = []
    i = 0
    while i < len(toks):
        chunk = toks[i:i+target_tokens]
        out.append(enc.decode(chunk))
        i += target_tokens
    return out

def embed_chunks(chunks: List[str]) -> Optional[List[List[float]]]:
    if not OPENAI_KEY or not chunks:
        return None
    client = OpenAI(api_key=OPENAI_KEY)
    resp = client.embeddings.create(model="text-embedding-3-small", input=chunks)
    return [d.embedding for d in resp.data]

def ensure_drive_client():
    if not DRIVE_SA_JSON:
        return None
    creds = service_account.Credentials.from_service_account_info(json.loads(DRIVE_SA_JSON))
    return build("drive", "v3", credentials=creds, cache_discovery=False)

def fetch_drive_file_bytes(file_id: str) -> bytes:
    svc = ensure_drive_client()
    if not svc:
        raise RuntimeError("Drive service account not configured")
    request = svc.files().get_media(fileId=file_id)
    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, request, chunksize=5 * 1024 * 1024)
    done = False
    while not done:
        status, done = downloader.next_chunk()
    return fh.getvalue()
  def upsert_document(conn, ingest_id, filename, folder, mime_type, source_link, drive_file_id,
                    size_bytes, checksum, summary, full_text, metadata):
    with conn.cursor() as cur:
        cur.execute("""
        insert into documents
          (ingest_id, filename, folder, mime_type, source_link, drive_file_id,
           size_bytes, checksum, summary, full_text, metadata)
        values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        on conflict (ingest_id) do update set
          filename=excluded.filename,
          folder=excluded.folder,
          mime_type=excluded.mime_type,
          source_link=excluded.source_link,
          drive_file_id=excluded.drive_file_id,
          size_bytes=excluded.size_bytes,
          checksum=excluded.checksum,
          summary=excluded.summary,
          full_text=excluded.full_text,
          metadata=excluded.metadata
        returning id;
        """, (ingest_id, filename, folder, mime_type, source_link, drive_file_id,
              size_bytes, checksum, summary, full_text, json.dumps(metadata)))
        row = cur.fetchone()
        return row["id"]

def insert_chunks(conn, doc_id, chunks, embeds):
    with conn.cursor() as cur:
        cur.execute("delete from document_chunks where document_id=%s", (doc_id,))
        for i, text in enumerate(chunks):
            emb = embeds[i] if embeds else None
            cur.execute("""
              insert into document_chunks (document_id, chunk_index, content, embedding, metadata)
              values (%s,%s,%s,%s,%s)
            """, (doc_id, i, text, emb, json.dumps({})))
          @APP.get("/healthz")
def healthz():
    return {"ok": True}

def check_auth(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ", 1)[1]
    if token != AUTH_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized")

@APP.post("/ingest")
async def ingest(
    request: Request,
    authorization: str = Header(default=""),
    id: Optional[str] = Form(default=None),
    timestamp: Optional[str] = Form(default=None),
    filename: Optional[str] = Form(default=None),
    folder: Optional[str] = Form(default=None),
    file_url: Optional[str] = Form(default=None),
    summary: Optional[str] = Form(default=None),
    source: Optional[str] = Form(default=None),
    drive_file_id: Optional[str] = Form(default=None),
    mime_type: Optional[str] = Form(default=None),
    file: Optional[UploadFile] = File(default=None),
):
    check_auth(authorization)

    payload = {}
    content_bytes = None

    if request.headers.get("content-type", "").startswith("application/json"):
        payload = await request.json()
        id = payload.get("id"); timestamp = payload.get("timestamp")
        filename = payload.get("filename"); folder = payload.get("folder")
        file_url = payload.get("file_url"); summary = payload.get("summary")
        source = payload.get("source"); drive_file_id = payload.get("drive_file_id")
        mime_type = payload.get("mime_type")

    ingest_id = id or hashlib.sha1(f"{filename}-{timestamp}-{file_url}".encode()).hexdigest()
    folder = folder or "Reference"

    if file is not None:
        content_bytes = await file.read()
        filename = filename or file.filename
    elif drive_file_id:
        content_bytes = fetch_drive_file_bytes(drive_file_id)
    elif file_url:
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await client.get(file_url, follow_redirects=True)
            resp.raise_for_status()
            content_bytes = resp.content

    if not filename:
        filename = f"untitled-{ingest_id}.bin"

    checksum = sha256_bytes(content_bytes) if content_bytes else None
    size_bytes = len(content_bytes) if content_bytes else None

    text = ""
    if content_bytes:
        text = extract_text_from_pdf_bytes(content_bytes) if filename.lower().endswith(".pdf") \
            else (ocr_image_bytes(content_bytes) if mime_type and mime_type.startswith("image") else content_bytes.decode("utf-8", errors="ignore"))

    chunks = chunk_text(text) if text else []
    embeds = embed_chunks(chunks) if chunks else None

    with db() as conn:
        doc_id = upsert_document(
            conn, ingest_id, filename, folder, mime_type, file_url,
            drive_file_id, size_bytes, checksum, summary, text,
            {"source": source, "timestamp": timestamp})
        if chunks:
            insert_chunks(conn, doc_id, chunks, embeds)
        conn.commit()

    return JSONResponse({"status": "ok", "ingest_id": ingest_id, "chunks": len(chunks)})
  @APP.get("/search")
async def search(q: str, k: int = 10, folder: Optional[str] = None):
    with db() as conn, conn.cursor() as cur:
        if OPENAI_KEY:
            client = OpenAI(api_key=OPENAI_KEY)
            emb = client.embeddings.create(model="text-embedding-3-small", input=q).data[0].embedding
            sql = """
            with c as (
              select dc.*, (dc.embedding <#> %s::vector) as dist
              from document_chunks dc
              where dc.embedding is not null
              order by dc.embedding <#> %s::vector
              limit %s
            )
            select c.content, c.dist, d.filename, d.folder, d.summary, d.source_link
            from c join documents d on d.id = c.document_id
            {folder_filter}
            order by c.dist asc
            limit %s;
            """.format(folder_filter=("where d.folder = %s" if folder else ""))
            params = (emb, emb, k*5) + ((folder,) if folder else tuple()) + (k,)
            cur.execute(sql, params)
            rows = cur.fetchall()
        else:
            sql = """
            select d.filename, d.folder, d.summary, d.source_link,
                   ts_rank_cd(to_tsvector('english', coalesce(d.full_text,'')), plainto_tsquery(%s)) as rank
            from documents d
            where to_tsvector('english', coalesce(d.full_text,'')) @@ plainto_tsquery(%s)
            {folder_filter}
            order by rank desc
            limit %s;
            """.format(folder_filter=("and d.folder = %s" if folder else ""))
            params = (q, q) + ((folder,) if folder else tuple()) + (k,)
            cur.execute(sql, params)
            rows = cur.fetchall()
    return rows
