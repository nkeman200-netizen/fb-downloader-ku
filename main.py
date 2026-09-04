from flask import Flask, render_template, request, jsonify
import yt_dlp

app = Flask(__name__)

# Halaman utama, menampilkan file index.html
@app.route('/')
def index():
    return render_template('index.html')

# Jalur untuk memproses link video
@app.route('/get-video', methods=['POST'])
def get_video():
    data = request.json
    url = data.get('url')

    if not url:
        return jsonify({'error': 'URL tidak boleh kosong'}), 400

    # Pengaturan untuk yt-dlp
    ydl_opts = {
        'format': 'best', # Otomatis mencari resolusi terbaik
        'quiet': True     # Menyembunyikan log di terminal agar bersih
    }

    try:
        # Proses ekstraksi link
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info_dict = ydl.extract_info(url, download=False)
            video_url = info_dict.get('url')
            title = info_dict.get('title', 'Video_Facebook')
            
            # Kirim kembali link asli video ke tampilan web
            return jsonify({'video_url': video_url, 'title': title})
            
    except Exception as e:
        return jsonify({'error': 'Gagal mengambil video. Pastikan link benar dan video bersifat publik.'}), 500

# Ubah baris ini
# app.run(debug=True)

# Menjadi seperti ini (Kita gunakan port 8080, dan sekalian menyiapkan untuk HP-mu nanti)import os

if __name__ == '__main__':
    # Mengambil port dari server internet, atau gunakan 8080 jika di laptop
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)