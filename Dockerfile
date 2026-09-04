# Gunakan image resmi Python yang ringan
FROM python:3.11-slim

# Install library sistem ffmpeg (sangat disarankan untuk yt-dlp agar proses ekstraksi lancar)
RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*

# Tentukan direktori kerja di dalam container
WORKDIR /app

# Salin file requirements dan install dependensi
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Salin seluruh kode proyek ke dalam container
COPY . .

# Beritahu Docker bahwa aplikasi berjalan di port 8080 (sesuai kode main.py Anda)
EXPOSE 8080

# Jalankan Flask menggunakan Gunicorn untuk lingkungan production VPS
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "main:app"]
