<h1 align="center">Vietnamese AI Video Dubber</h1>

<p align="center">Lồng tiếng video sang tiếng Việt, chạy hoàn toàn trên máy, hoàn toàn miễn phí — nhận diện Whisper, dịch AI, thuyết minh VieNeu-TTS / Edge-TTS. Không API key, không cloud.</p>

<p align="center">
<a href="README.md">English</a> | Tiếng Việt
</p>

https://github.com/user-attachments/assets/68afd856-7f68-4383-b93d-7c73194f4c42

![Giao diện ViVidDubber: hàng đợi job có tiến độ và file tải về, khung preview video](docs/screenshots/queue-dark.png)

<p align="center">
<img src="docs/screenshots/add-video-light.png" alt="Bảng thêm video (giao diện sáng)" width="68%">
&nbsp;
<img src="docs/screenshots/mobile-vi.png" alt="Hàng đợi trên điện thoại, giao diện tiếng Việt" width="24%">
</p>

Biến video tiếng nước ngoài (Anh, Trung, Nhật) thành video có phụ đề tiếng Việt và giọng thuyết minh tiếng Việt. Mọi thứ chạy trên máy của bạn; dùng các engine offline thì không có dữ liệu nào rời khỏi máy.

```text
video -> (cắt, tuỳ chọn) -> audio -> phụ đề (Whisper) -> dịch sang Việt -> lồng tiếng (VieNeu-TTS / Edge-TTS) -> MP4 có phụ đề Việt burn sẵn
```

## Tính năng

- **Nhận diện giọng nói**: Faster-Whisper chạy GPU (tự quay về CPU), ngôn ngữ nguồn Anh, Trung hoặc Nhật.
- **Dịch**: HuggingFace Hy-MT2-1.8B (offline, 4-bit, mặc định), Google Translate (online, miễn phí), Gemini API (online, dùng key của bạn), Claude (online, dùng gói Claude Pro/Max của bạn, không cần API key) hoặc EnViT5 (offline, chỉ từ tiếng Anh).
- **Lồng tiếng**: VieNeu-TTS v3 Turbo (offline, 23 giọng Việt, clone giọng, mặc định) hoặc Edge-TTS (online, 2 giọng). Mỗi câu tự khớp với thời gian phụ đề.
- **Sửa bản dịch**: tick *dừng sau khi dịch* thì job chờ sau bước dịch; `[sửa phụ đề]` mở từng dòng cạnh câu gốc, lưu là chạy tiếp sang lồng tiếng. Dùng được cả với job đã xong: chỉ những dòng sửa mới được đọc lại. Trình sửa đánh dấu các câu nên xem lại (chưa dịch, mất số, tên giữ nguyên ở câu này nhưng đổi ở câu khác, cùng câu gốc mà dịch hai kiểu, quá nhiều chữ so với thời gian) và có thể chỉ hiện các câu đó.
- **Giữ nhạc nền**: tuỳ chọn tách giọng (Demucs `htdemucs`, model ~80 MB, chạy được trên GPU 4 GB) bỏ giọng gốc, giữ nhạc/hiệu ứng dưới giọng Việt.
- **Chèn nhạc nền**: tải lên file nhạc riêng (mp3, wav, m4a…), lặp lại suốt video dưới giọng Việt với mức âm lượng riêng.
- **Video**: burn phụ đề Việt (dùng NVENC nếu có), MP4 phụ đề mềm, cắt đoạn (thời điểm bắt đầu/kết thúc), lật ngang, làm mờ dải đáy để che phụ đề có sẵn của video gốc, ghi "Cre: <tên kênh>" lên video, và khung dọc 9:16 cho Reels/Shorts (giữ nguyên cả hình trên nền mờ, hoặc cắt lấy phần giữa theo 4:5; dải tiêu đề phía trên và một dòng chữ phía dưới).
- **Chỉ phụ đề**: bỏ tick lồng tiếng để có video burn phụ đề Việt, giữ nguyên audio gốc.
- **Hàng đợi**: nhiều file hoặc cả playlist YouTube, chạy lần lượt; tạm dừng / tiếp tục / huỷ; tải tất cả kết quả thành file zip.
- **Cắt bỏ một đoạn khỏi video đã xong**: nút `[cắt]` trên job đã xong bỏ đoạn từ điểm đầu đến điểm cuối khỏi các file kết quả rồi nối phần còn lại, không chạy lại nhận dạng, dịch hay lồng tiếng.
- **Phụ đề có sẵn trên YouTube**: video có phụ đề do người đăng tải lên (đúng ngôn ngữ nguồn) thì app tải luôn và bỏ qua bước Whisper; phụ đề tự động của YouTube không dùng. Không áp dụng khi cắt video.
- **Bỏ đoạn sponsor**: tick *cắt bỏ đoạn quảng cáo sponsor* dưới ô link để cắt các đoạn quảng cáo nhà tài trợ mà cộng đồng [SponsorBlock](https://sponsor.ajay.app) đã đánh dấu. Khi đó phụ đề có sẵn của video không dùng (sẽ lệch giờ); tuỳ chọn này bị bỏ qua khi cắt video hoặc dùng file `.srt` tải lên.
- **Giao diện web**: tiếng Anh / tiếng Việt, sáng / tối.
- **Không dùng API trả phí.**

## Hiệu năng

Số liệu thật từ `jobs/stats.json` (thời gian cả job: nhận diện, dịch, lồng tiếng, burn phụ đề), cấu hình mặc định: Whisper chạy GPU, Hy-MT2 chạy GPU, VieNeu-TTS chạy GPU.

| Độ dài video | Thời gian xử lý | Tỉ lệ |
|---|---|---|
| 5 phút 59 giây | 1 phút 15 giây | 0.21× |
| 24 phút 20 giây | 3 phút 10 giây | 0.13× |
| 30 phút 10 giây | 5 phút 32 giây | 0.18× |
| 33 phút 36 giây | 6 phút 15 giây | 0.19× |
| 36 phút 27 giây | 6 phút 52 giây | 0.19× |
| 91 phút 8 giây | 11 phút 30 giây | 0.13× |

| Thời gian xử lý theo độ dài video | Tỉ lệ xử lý / độ dài video |
|---|---|
| ![Thời gian xử lý theo độ dài video, 9 job thật](docs/screenshots/benchmark-time-vi.png) | ![Tỉ lệ xử lý/video theo độ dài video; mọi job đều dưới đường 1x](docs/screenshots/benchmark-ratio-vi.png) |

Biểu đồ (lấy từ trang "Benchmark Thuyết Minh") vẽ 9 job chạy GPU, video từ 5 phút trở lên, ghi từ 2026-10-02 sau các commit tăng tốc. Mọi chấm đều nằm dưới đường 1×, tức xử lý nhanh hơn thời lượng video.

Video 30 phút mất khoảng 5–7 phút. Job đầu tiên sau khi khởi động server chậm hơn một chút vì phải nạp model (~11 giây cho model dịch, ~13 giây cho VieNeu).

**Cấu hình máy test:**

| Thành phần | Thông số |
|---|---|
| GPU | NVIDIA GeForce RTX 3050 Laptop GPU (4 GB VRAM) |
| CPU | Intel Core i5-11400H (12 luồng) |
| RAM | 16 GB |
| CUDA / driver | CUDA 12.6, driver 615.71.09 |
| PyTorch | 2.14.0+cu126 |

Mỗi job lồng tiếng xong sẽ thêm một dòng vào `jobs/stats.json` (độ dài video, thời gian xử lý, GPU, thiết bị, provider); đọc lại qua `GET /api/stats`.

## Yêu cầu hệ thống

| Thành phần | Bắt buộc | Ghi chú |
|---|---|---|
| Python | ✔ | ≥ 3.10, < 3.14 |
| [uv](https://docs.astral.sh/uv/) | ✔ | Quản lý package + môi trường ảo |
| [ffmpeg](https://ffmpeg.org/) | ✔ | Xử lý video/audio |
| GPU NVIDIA (CUDA) | ✖ | Rất nên có (4 GB là đủ); không có vẫn chạy được trên CPU nhưng chậm hơn nhiều |
| Internet | Chỉ lúc cài đặt | Cài đặt và tải model lần đầu; Google Translate, Edge-TTS và link YouTube thì cần mạng mỗi lần dùng |

Cài đặt nền tảng:

```bash
# Ubuntu/Debian
sudo apt update && sudo apt install -y ffmpeg git
curl -LsSf https://astral.sh/uv/install.sh | sh

# macOS (Homebrew)
brew install ffmpeg git
curl -LsSf https://astral.sh/uv/install.sh | sh

# Windows: tải ffmpeg tại https://ffmpeg.org/download.html
# rồi cài uv:  powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
```

## Cài đặt và chạy

```bash
git clone https://github.com/ledangquangdangquang/ViVidDubber
cd ViVidDubber
uv sync --frozen               # cài toàn bộ dependencies (gồm VieNeu-TTS)
uv run python app.py           # khởi động server
```

> `uv sync --frozen` dùng lock file có sẵn, tránh lỗi phân giải `vieneu` trên một số máy.

Mở **http://127.0.0.1:8787**.

## Dùng giao diện web

1. Bấm **+ thêm video** (hoặc phím `N`). Một bảng trượt ra từ bên phải chứa mọi tuỳ chọn.
2. Chọn **nguồn**: file trên máy (chọn nhiều file cùng lúc) hoặc link/playlist YouTube (bấm *phân tích* rồi tick các video muốn chạy).
3. Có thể đặt **cắt từ / đến** (`90`, `1:30`, `1:02:03`) để chỉ xử lý một đoạn.
4. Chọn **ngôn ngữ video** (Anh / Trung / Nhật). Bước này quan trọng: chọn sai thì Whisper sẽ dịch sang ngôn ngữ đó trước và chất lượng giảm.
5. Chỉnh phụ đề (cỡ chữ, làm mờ phụ đề gốc ở đáy, lật video, ghi tên nguồn) và lồng tiếng (âm lượng audio gốc, mặc định 10%; âm lượng giọng Việt; engine; giọng đọc — bấm *nghe* để nghe thử).
6. Bấm **thêm vào hàng đợi**. Job chạy lần lượt; mỗi dòng hiện bước đang chạy (`Bước 6/7 · Lồng tiếng · 90%`) cùng `[dừng] [tiếp] [huỷ]`.
7. Tải kết quả ngay trên dòng của job:

| File | Nội dung |
|---|---|
| `vi_burned.mp4` | Giọng Việt + phụ đề Việt burn sẵn (kết quả chính) |
| `vi_dub.mp4` | Giọng Việt + phụ đề mềm |
| `vi_soft.mp4` | Audio gốc + phụ đề Việt mềm |
| `vi.srt` / `original.srt` | Phụ đề tiếng Việt / phụ đề gốc |
| `audio.wav`, `input` | Audio đã tách, video nguồn |

File nằm trong `jobs/<job-id>/`. Nút `EN | VI` và nút mặt trời/mặt trăng trên thanh trên cùng đổi ngôn ngữ giao diện và theme (trình duyệt tự nhớ lựa chọn).

## Model tải về nằm ở đâu?

Whisper, Hy-MT2-1.8B, EnViT5 và VieNeu-TTS tự tải qua Hugging Face Hub khi dùng lần đầu, vào cache dùng chung:

- Linux/macOS: `~/.cache/huggingface/hub/`
- Windows: `%USERPROFILE%\.cache\huggingface\hub\`

Mỗi model có một thư mục `models--<org>--<tên>/`, ví dụ `models--Systran--faster-whisper-medium`, `models--tencent--Hy-MT2-1.8B`, `models--VietAI--envit5-translation`, `models--pnnbao-ump--VieNeu-TTS-v3-Turbo`. Chưa chạy job với engine nào thì chưa tải engine đó. Muốn đổi chỗ lưu, đặt biến `HF_HOME` trước khi chạy `uv run python app.py`.

## Ngôn ngữ nguồn

| Ngôn ngữ | Whisper | Dịch |
|---|---|---|
| Tiếng Anh (mặc định) | ✔ | Hy-MT2, Google, Gemini, Claude, EnViT5 |
| Tiếng Trung | ✔ | Hy-MT2, Google, Gemini, Claude |
| Tiếng Nhật | ✔ | Hy-MT2, Google, Gemini, Claude |

Với tiếng Trung và tiếng Nhật, Whisper nhận thêm một câu gợi ý dấu câu cho mỗi đoạn 30 giây (thiếu nó Whisper bỏ hết dấu câu và viết chữ phồn thể), và câu được cắt tại `。？！` với giới hạn độ dài ngắn hơn. EnViT5 chỉ dịch từ tiếng Anh nên giao diện khoá nó với các ngôn ngữ khác.

## Model dịch — chọn cái nào?

| | Hy-MT2-1.8B (mặc định) | Google Translate | Gemini API | Claude (Pro/Max) | EnViT5 |
|---|---|---|---|---|---|
| **API key** | Không | Không | `GEMINI_API_KEY` | Không (đăng nhập Claude Code) | Không |
| **Cần internet khi chạy** | Không | Có | Có | Có | Không |
| **Dung lượng tải** | ~3.5 GB | 0 | 0 | 0 | ~2.1 GB |
| **VRAM** | ~1.2 GB (4-bit) | — | — | — | GPU không bắt buộc |
| **Chất lượng** | Tốt nhất | Tốt | Dịch theo ngữ cảnh | Dịch theo ngữ cảnh | Khá |
| **Ngôn ngữ nguồn** | Anh, Trung, Nhật | Anh, Trung, Nhật | Anh, Trung, Nhật | Anh, Trung, Nhật | Chỉ tiếng Anh |

Model dịch offline được giữ trong bộ nhớ giữa các job, nên chỉ job đầu tiên mất thời gian nạp.

### Gemini API

Lấy key miễn phí ở <https://aistudio.google.com/apikey> rồi chạy server kèm key: `GEMINI_API_KEY=key-của-bạn uv run python app.py`. Không có key thì giao diện khoá lựa chọn này. Các biến `GEMINI_MODEL`, `GEMINI_FALLBACK_MODELS`, `GEMINI_BATCH_SIZE`: xem [README tiếng Anh](README.md#gemini-api).

### Claude (gói Pro/Max)

Dùng lệnh [Claude Code](https://claude.com/claude-code) trên máy với gói Claude của bạn, không cần API key. Cài đặt, đăng nhập một lần bằng `claude auth login`, rồi chạy server. Chưa đăng nhập thì giao diện khoá lựa chọn này.

- App không truyền các biến `ANTHROPIC_*` cho lệnh này, nên key có sẵn trên máy không bị tính tiền.
- Dịch tính vào hạn mức của gói. Hết hạn mức thì job báo lỗi; `↻ chạy lại job lỗi` sẽ dịch tiếp từ chỗ dừng. Nếu bạn đã bật "extra usage" trả phí trong tài khoản Claude, phần vượt hạn mức có thể bị tính tiền.
- Model là Sonnet, ~60 dòng mỗi lần gửi, kèm 120 dòng đã dịch gần nhất để giữ nhất quán tên và cách xưng hô.

### Hy-MT2-1.8B

Chạy `tencent/Hy-MT2-1.8B` trực tiếp bằng Transformers, mặc định **lượng tử hoá 4-bit** (bitsandbytes): ~1.2 GB VRAM thay vì ~3.4 GB.

| Biến | Mặc định | Mô tả |
|---|---|---|
| `HF_TRANSLATE_REPO` | `tencent/Hy-MT2-1.8B` | Model trên HuggingFace (vd. `tencent/Hy-MT2-7B`: chậm hơn, dịch tốt hơn) |
| `HF_TRANSLATE_BATCH_SIZE` | `20` | Số dòng dịch mỗi lần gọi |
| `HF_TRANSLATE_DEVICE` | tự động | `cpu` hoặc `cuda`; với job từ giao diện, ô "dịch (offline)" được ưu tiên |
| `HF_TRANSLATE_QUANT` | `4bit` | `4bit` hoặc `none` (FP16) |

### Google Translate

Endpoint miễn phí, không cần key. Gửi theo từng cụm 20 dòng, có thử lại; dòng vẫn lỗi sẽ giữ câu gốc và hiện thành cảnh báo trên job.

### EnViT5

Model offline `VietAI/envit5-translation`, chỉ dịch Anh → Việt.

| Biến | Mặc định | Mô tả |
|---|---|---|
| `ENVIT5_MODEL` | `VietAI/envit5-translation` | Tên model trên HuggingFace |
| `ENVIT5_BATCH_SIZE` | `20` | Số dòng dịch mỗi lần gọi |

> Nếu gặp lỗi triton không biên dịch được CUDA, đặt `CC=/usr/bin/gcc` trước khi chạy (code cũng tự đặt fallback này).

## Whisper (nhận diện giọng nói)

Giao diện gửi model (mặc định `large-v3-turbo`: nhanh hơn `medium` ~40%, cùng ~1.2 GB VRAM, bắt được vài từ `medium` bỏ sót) và thiết bị (mặc định `GPU`, kiểu tính `int8_float16`, ~1.2 GB VRAM). Khi GPU hết bộ nhớ, server gỡ model dịch ra rồi thử lại trên GPU, nếu vẫn lỗi thì chuyển sang CPU `int8`.

Biến môi trường là giá trị mặc định cho các lệnh gọi API không gửi những trường này:

| Biến | Mặc định | Mô tả |
|---|---|---|
| `WHISPER_DEVICE` | `cpu` | `cpu` hoặc `cuda` |
| `WHISPER_COMPUTE_TYPE` | `int8` | `int8`, `int8_float16`, `float16`, `float32` (các kiểu half-precision chỉ chạy GPU; trên CPU tự đổi thành `int8`) |
| `WHISPER_BEAM_SIZE` | `1` | Cao hơn = chính xác hơn, chậm hơn |
| `SUBTITLE_MAX_CHARS` | `80` | Số ký tự tối đa mỗi phụ đề trên màn hình; dịch và lồng tiếng vẫn dùng nguyên câu |

## Lồng tiếng (TTS)

| | VieNeu-TTS (mặc định) | Edge-TTS |
|---|---|---|
| **Model** | [`pnnbao-ump/VieNeu-TTS-v3-Turbo`](https://huggingface.co/pnnbao-ump/VieNeu-TTS-v3-Turbo) (PyTorch trên GPU, ONNX trên CPU) | Giọng neural của Microsoft |
| **Chạy** | **Offline** (GPU hoặc CPU) | Online (Microsoft) |
| **Giọng** | **23** (Bắc / Trung / Nam) | 2 (Hoài My, Nam Minh) |
| **Audio** | **48 kHz** | 44.1 kHz |
| **Clone giọng** | ✅ mẫu 3–8 giây, lưu lại để dùng tiếp | ❌ |
| **Dung lượng model** | ~900 MB (tải lần đầu) | 0 |

Trên GPU, VieNeu tổng hợp tất cả câu trong một lần chạy theo lô; trên CPU dùng backend ONNX. Câu đọc dài hơn khoảng thời gian của phụ đề sẽ được đọc lại nhanh hơn (Edge-TTS) hoặc kéo giãn thời gian.

Mức trộn mặc định: audio gốc 10%, giọng Việt 200%; đặt audio gốc 0% để thay hẳn audio gốc. Bật "bỏ giọng gốc, giữ nhạc nền" thì thanh audio gốc chỉnh mức nhạc nền (nên 60–100%).

## Video kết quả

- Burn phụ đề dùng `h264_nvenc` nếu bộ mã hoá GPU hoạt động, không thì dùng `libx264`. Ép dùng CPU bằng `BURN_ENCODER=libx264`.
- Khi bật lồng tiếng, hình được burn song song trong lúc tạo giọng đọc, sau đó chỉ việc chép audio vào.
- **Lật video** lật hình trước khi vẽ phụ đề, nên phụ đề vẫn đọc xuôi. **Làm mờ** (0–30% chiều cao) làm mờ dải đáy nằm dưới phụ đề mới. **Tên nguồn** burn dòng "Cre: <tên>" ở góc trên trái; với link YouTube tên là tên kênh, tự điền khi bấm *phân tích* và sửa được. Cả ba chỉ áp dụng cho `vi_burned.mp4`.
- **Video dọc 9:16** đặt hình (kèm phụ đề và tên nguồn) vào khung 1080×1920, giữa hai dải màu; dải trên ghi tiêu đề, dải dưới ghi một dòng chữ (mỗi dòng tối đa 40 ký tự, để trống = dải trơn). Mặc định giữ nguyên cả hình, phần trống là chính video đó làm mờ; chọn *cắt 4:5* thì hình to hơn nhưng video ngang mất hai mép trái phải. Chỉ áp dụng cho `vi_burned.mp4`.

## API

- `POST /api/jobs`: tạo job (multipart `file` + các tuỳ chọn, hoặc `video_url` cho một video YouTube)
- `POST /api/resolve`: tách link/playlist YouTube thành URL từng video
- `GET /api/queue`, `GET /api/jobs/{id}`: trạng thái hàng đợi / job
- `POST /api/jobs/{id}/pause`, `/resume`, `/cancel`: điều khiển job
- `GET /api/jobs/{id}/download/{kind}`: tải một kết quả; `GET /api/jobs/download-all`: zip mọi bản lồng tiếng đã xong
- `GET /api/config`, `GET /api/stats`: cấu hình server, số liệu benchmark
- `GET|POST /api/clone-voices`, `DELETE /api/clone-voices/{name}`: giọng clone đã lưu
- `POST /api/preview-voice`: đoạn giọng nghe thử

Tắt máy: tick `tắt máy khi xong hàng đợi` trên đầu hàng đợi; job cuối xong thì máy tắt sau 60 giây đếm ngược (huỷ được).

Bàn phím: mọi tính năng dùng được không cần chuột, kiểu vim. `j`/`k` chuyển job, `f` gắn chữ cái lên mọi nút và ô nhập (gõ chữ đó để bấm), `?` xem hết phím tắt.

Job burn: trong form thêm video, `kéo vị trí trên nền đen` đặt vị trí trước khi tải video (lưu vào preset); `[vị trí]` trên job mở một khung hình của video để kéo thẻ tiêu đề, chữ Cre và phụ đề (lên xuống) đến chỗ bạn muốn, và thêm tối đa 5 dòng chữ tuỳ ý; lưu lại thì job đã xong được render lại.

Job đã xong: `[làm lại]` render lại video với code hiện tại (dùng lại phụ đề, bản dịch và giọng đọc); `[thư mục]` mở video thành phẩm trong trình quản lý file.

Các trường chính của `POST /api/jobs`: `source_lang` (`en`/`zh`/`ja`), `whisper_model`, `whisper_device`, `translation_provider` (`huggingface`/`google`/`gemini`/`claude`/`envit5`), `translate_device`, `translate`, `dub`, `tts_provider` (`vieneu`/`edge`), `tts_voice`, `tts_device`, `background_volume` (0–1), `voice_volume`, `separate_vocals` / `separate_device`, `music_file` / `music_volume` (0–1), `review_srt`, `subtitle_font_size`, `trim_start`, `trim_end`, `flip`, `cover_bottom` (0–0.4), `vertical` / `vertical_layout` (`fit`/`crop`) / `title_top` / `title_bottom` (≤ 40 ký tự), `title_bar` (thẻ tiêu đề trong mờ ở trên ghi tiêu đề video đã dịch), `show_source`, `source_credit`, `credit_position` (`tl`/`tr`/`bl`/`br`), `credit_style` (`outline`/`shadow`/`emboss`/`box`), `credit_font` (`sans`/`serif`/`mono`), `credit_opacity` (0.1–1), `clone_ref_audio` / `clone_voice_name`.

## Câu hỏi thường gặp

**Có dòng chưa được dịch?**
Các dòng đó hiện thành cảnh báo trên job. Thường do Google giới hạn tốc độ; dòng lỗi được dịch lại từng dòng, nếu vẫn lỗi thì giữ câu gốc thay vì dịch sai.

**Bản dịch kém, đọc như bị dịch hai lần?**
Kiểm tra ô ngôn ngữ video. Video tiếng Nhật mà chạy với "Tiếng Anh" thì Whisper dịch sang tiếng Anh trước, rồi mới dịch sang tiếng Việt.

**Job báo lỗi "Whisper không nhận ra lời nói nào…"?**
Video (hoặc đoạn đã cắt) không có lời nói, ví dụ chỉ có nhạc.

**Video Bilibili chỉ 360p, hoặc không lấy được phụ đề?**
Link Bilibili (`bilibili.com/video/BV…`, video nhiều phần thì mỗi phần một job) chạy như link YouTube, nhưng khi chưa đăng nhập Bilibili chỉ cho tối đa 360p và không cho phụ đề CC. Chạy server với cookie của trình duyệt đang đăng nhập Bilibili (đóng trình duyệt trước): `YTDLP_COOKIES_FROM_BROWSER=firefox uv run python app.py`. Khi đó phụ đề CC của người đăng thay cho Whisper; phụ đề AI của Bilibili (`ai-zh`) và danmaku thì không dùng.

**YouTube báo "Sign in to confirm you're not a bot"?**
yt-dlp cần một JavaScript runtime để giải thử thách của YouTube; thiếu nó thì YouTube coi request là bot. App tự bật **Node.js** hoặc **Deno** (cài một trong hai), còn bộ giải đi kèm dependency `yt-dlp-ejs`, nên thường chỉ cần `uv sync` và có JS runtime trên `PATH`. Khi một job dính lỗi này, app dừng luôn các job YouTube còn lại thay vì để lỗi từng cái; xử lý xong thì bấm **↻ retry failed**. Vẫn bị chặn (log có `HTTP Error 429: Too Many Requests` nghĩa là IP đang bị giới hạn, cập nhật yt-dlp không giúp được)? Chờ vài tiếng, khởi động lại router để đổi IP, hoặc dùng cookie YouTube của bạn:

- Đọc thẳng từ trình duyệt đang đăng nhập YouTube (đóng trình duyệt trước): `YTDLP_COOKIES_FROM_BROWSER=firefox uv run python app.py` (dùng được cả `chrome`, `brave`, `edge`, …).
- Hoặc xuất file `cookies.txt` [theo hướng dẫn của yt-dlp](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies): `YTDLP_COOKIES=/đường/dẫn/cookies.txt uv run python app.py`.

Tài khoản tải nhiều có thể bị YouTube gắn cờ, nên dùng tài khoản phụ.

**File quá lớn?**
Tối đa 2 GB mỗi file, không giới hạn số job. Job đã xong được giữ cho tới khi bạn xoá.
