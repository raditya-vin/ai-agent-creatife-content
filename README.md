# Autonomous AI Content Creator

Fondasi MVP untuk produk produksi konten AI. Implementasi saat ini menyediakan
unggah media tervalidasi, penyimpanan byte media di SQLite atau Supabase Storage,
metadata SQLite persisten, UI Studio untuk mengunggah dan meninjau media, serta agent
analisis foto/video dan tujuh tahap content workflow. Integrasi provider tetap
memerlukan kredensial yang sah; tahap yang tidak tersedia melaporkan statusnya
dan tidak membuat output pengganti.

## Arsitektur

```text
Browser (Next.js / TypeScript / Tailwind)
              │ REST /api
              ▼
FastAPI ───── Python sqlite3 ───── SQLite lokal
   ├──────── Storage adapter ── SQLite BLOB atau Supabase Storage
   ├──────── Gemini Interactions API / Files API ── planning, copy, subtitles, QC
   └──────── Local renderers ── Pillow images/posters, FFmpeg video/animation
```

Workflow saat ini berjalan sinkron sebagai: planner → graphic designer → video
editor → animation generator → audio/subtitle → copywriting → quality control.
Pilih hingga empat foto/video pada Media Library. Tidak ada auto-upload atau
penjadwalan publikasi. Worker Redis/Celery untuk proses panjang dan orkestrasi
LangGraph belum ditambahkan.

## Menjalankan lokal

Prasyarat: Node.js 20+, Python 3.14, dan npm.

Di Windows, jalankan `start-supabase.bat` untuk menyimpan media di Supabase, atau `start-local.bat` untuk mode lokal. Shortcut **AI Content Creator** di Desktop membuka backend, frontend, dan browser.

1. Backend:

   ```powershell
   cd backend
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   Copy-Item .env.example .env
   uvicorn main:app --reload --port 8001
   ```

   Backend tersedia di `http://localhost:8001`; dokumentasi API di
   `http://localhost:8001/docs`. Mode lokal menyimpan metadata dan byte file media
   baru di `backend/data/content_creator.db` (tabel `media_assets` dan
   `media_objects`). File dari versi lama tetap bisa dibaca dari `backend/data/media`.

2. Frontend, di terminal lain:

   ```powershell
   cd frontend
   npm install
   Copy-Item .env.example .env.local
   npm run dev
   ```

   Buka `http://localhost:3000`.

## Konfigurasi

Lihat `backend/.env.example`. `STORAGE_BACKEND=local` tidak memerlukan
kredensial. Untuk Supabase Storage, set `STORAGE_BACKEND=supabase`,
`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, dan `SUPABASE_STORAGE_BUCKET`.
Untuk menjalankan workflow lama dengan metadata Supabase, set
`DATABASE_BACKEND=supabase` dan tetap gunakan `STORAGE_BACKEND=supabase`.
`SUPABASE_PROJECT_ID` opsional; backend otomatis memilih project terbaru yang
dibuat AI Content Creator. Service role key hanya digunakan backend; jangan
pernah menaruhnya di variabel `NEXT_PUBLIC_*`. Detail schema, RLS, migrasi,
dan konfigurasi aplikasi kedua ada di `backend/supabase/README.md`.

Analisis foto/video memerlukan `GEMINI_API_KEY` di environment backend.
`GEMINI_MODEL` memilih model; berkas kecil dikirim inline dan berkas lebih
besar memakai Gemini Files API lalu dihapus setelah analisis. Endpoint
`POST /api/media/{id}/analyze` mengembalikan hasil terstruktur; tanpa API key
endpoint menjawab HTTP 503 secara eksplisit. Kredensial tidak pernah dikirim ke
frontend. Panggilan model nyata memerlukan key valid dan akses ke Gemini API.
Dashboard, library media, dan startup backend tidak memerlukan Gemini API key;
hanya fitur analisis dan workflow berbasis Gemini yang memerlukannya.

Workflow menggunakan `GET /api/workflow/capabilities` untuk status konfigurasi
dan `POST /api/workflow/run` dengan `media_ids`, `platform` (`tiktok` atau
`instagram`), dan `brief` opsional. Gemini menghasilkan JSON tervalidasi untuk
storyboard, copywriting, subtitle/voiceover script, dan quality review. Graphic
designer menyusun poster PNG dari foto/video sumber dan design brief dengan
layout lokal (bukan AI image generation), animation generator menghasilkan
animated SVG, dan subtitle diekspor sebagai SRT. Poster Instagram berukuran
1080x1350 dan TikTok 1080x1920. Jika FFmpeg
tersedia dan diizinkan berjalan, video editor menggabungkan/menormalisasi klip
menjadi MP4 vertikal senyap. Output disimpan kembali sebagai media assets.

## Local Processing

Panel **Local Processing** memproses media di backend tanpa memanggil provider AI:

- `POST /api/local-processing/image` menghasilkan PNG/JPG dengan crop tengah
  otomatis ke rasio Instagram feed 4:5 atau TikTok/Reels 9:16, brightness,
  contrast, saturation, dan sharpness. Gambar dibatasi 40 megapiksel.
- `POST /api/local-processing/poster` membuat poster PNG dari template lokal,
  gambar produk, teks, warna, logo raster opsional, dan brief yang dapat diambil
  dari Content Planner.
- `POST /api/local-processing/video` menerima 1-4 klip foto/video, trim, cut
  atau fade, track audio opsional, dan file subtitle SRT opsional. Ekspor 720p
  vertikal; video hanya disimpan setelah FFprobe memvalidasi stream dan dimensi.
- `POST /api/local-processing/animation` membuat MP4 lokal dari foto dengan
  zoom/pan, fade, dan teks yang bergerak. Ini animasi template, bukan generative
  AI video.

Hasil baru disimpan terpisah di prefix `outputs/` dalam storage aktif, tampil
sebagai preview raster/video, dan dapat diunduh. File sumber tidak ditimpa.
Background removal sengaja tidak tersedia karena library lokal yang layak belum
terpasang; aplikasi tidak mengembalikan hasil cutout palsu. Endpoint local
processing hanya menerima koneksi loopback dan Origin yang diizinkan.

Ekspor video dan animasi memerlukan executable FFmpeg dan FFprobe yang dapat
dijalankan oleh OS. Jika kebijakan OS memblokirnya, API melaporkan kegagalan dan
tidak menyimpan MP4 yang belum terverifikasi. Resolusi/fps/threads dibatasi
untuk menjaga penggunaan memori dan CPU laptop.

### AI Provider Manager

Open **AI Providers** in the Studio to manage Gemini and Groq credentials and
provider routing. Gemini remains the multimodal provider for media analysis,
planning, subtitles, and quality review. Groq is a text-only alternative for
copywriting; it may incur provider charges, and automatic fallback is disabled
until explicitly enabled. The app does not set up or enable provider billing.
Model availability, connection verification, and successful generation are
tracked separately. Quota is shown only when the provider supplies rate-limit
headers; otherwise the dashboard says it was not reported.

Connecting a key only stores it in the backend user's Windows Credential
Manager. Keys are not stored in SQLite, returned by the API, or persisted in
browser storage. Existing environment keys remain supported. **Test Connection**
contacts the provider to validate the key and list models; **Test Generation**
is a separate explicit action, may use quota or incur charges, and saves
generated media to the local media library. No provider request is made just by
opening the settings page. The settings API accepts loopback clients only; this
unauthenticated app is for controlled local use, not shared or network-hosted
deployment.

Gemini image generation uses `gemini-nano-banana-3`. The Gemini API's Veo
preview was shut down in October 2026; the video-generation adapter therefore
uses the documented Gemini Omni Flash model `gemini-omni-1.2-flash` instead of
the unavailable Veo endpoint. Video generation is opt-in and not part of the
existing workflow run.

Batas yang ditampilkan apa adanya: audio TTS dan musik berlisensi belum
tersedia; source audio baru dapat ditambahkan sebagai track terpisah. Background
removal belum tersedia. FFmpeg/FFprobe dapat diblokir kebijakan OS; kegagalan
proses ditampilkan dan tidak disiasati. Tanpa `GEMINI_API_KEY`, run workflow
berbasis AI menjawab HTTP 503, tetapi Local Processing tetap dapat dipakai.

Backend mendukung SQLite bawaan Python untuk kompatibilitas dan mode
`DATABASE_BACKEND=supabase` untuk metadata workflow. `DATABASE_URL` menerima
format `sqlite:///path.db`; tabel `media_assets` mempertahankan nama dan kolom
metadata sebelumnya agar database SQLite yang ada tetap terbaca. Mode Supabase
memakai PostgREST/Auth untuk route bersama dan service-role key hanya untuk
kode backend terpercaya. CORS diatur melalui `CORS_ORIGINS`. Batas unggah
default 100 MiB dan dapat diubah lewat `MAX_UPLOAD_BYTES`.

## Status dan tahap implementasi

- **Tersedia:** validasi tipe/ukuran unggahan, penyimpanan lokal/Supabase,
  metadata media, UI library, analisis foto/video Gemini, tujuh modul workflow,
  poster PNG berbasis media sumber, animated SVG, file subtitle SRT, crop/resize dan penyesuaian
  gambar lokal, poster PNG lokal, serta preview/download output.
- **Bergantung konfigurasi:** perencanaan, copywriting, transkripsi, dan QC
  memerlukan Gemini API; video editing dan animasi MP4 memerlukan FFmpeg serta
  FFprobe yang diizinkan berjalan. Di lingkungan pengembangan saat ini,
  Windows Application Control memblokir FFmpeg, sehingga MP4 belum dapat
  dibuktikan/diuji langsung.
- **Belum tersedia:** background removal, TTS/audio rendering, penyedia musik
  berlisensi, login/tenant dan otorisasi, background jobs, editing timeline
  lanjutan, integrasi sosial, penjadwalan, analytics, dan pemantauan biaya.
- **Sebelum produksi:** tambahkan autentikasi dan isolasi tenant, migrasi
  database, batas/rate limit per pengguna, pemindaian konten, observability,
  lifecycle penyimpanan, dan pengujian deployment. Endpoint saat ini belum
  memiliki autentikasi dan hanya ditujukan untuk pengembangan terkontrol.

## Struktur

```text
backend/app/
  api/          REST endpoints
  core/         konfigurasi
  db/           koneksi dan model metadata
  services/     provider, workflow agents, renderers, dan adapter storage
frontend/app/   Next.js Studio UI
```

## Supabase shared database (foundation)

An initial shared schema and RLS migration is in
`backend/supabase/migrations/202612140001_shared_content.sql`, with setup,
table, API status, and partner connection notes in `backend/supabase/README.md`.
The current FastAPI routes still use SQLite and are local-only; the migration
does not by itself switch those routes to Supabase. Do not expose this backend
for shared access until JWT verification and per-project authorization are
implemented and verified. The existing SQLite records are not automatically
migrated. See the Supabase guide for requirements and verification steps.
