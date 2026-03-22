# High-Performance Creative Fabrica Async Scraper 🎨

Мощный асинхронный парсер для платформы Creative Fabrica, ориентированный на сбор графического контента, его валидацию и автоматизированную выгрузку в облачную базу данных.

## 🚀 Ключевые особенности
* **Async Engine:** Построен на `asyncio` и `Playwright` для параллельной обработки множества страниц одновременно.
* **Smart Validation:** Автоматическая фильтрация изображений по размеру и соотношению сторон (Aspect Ratio).
* **Supabase Integration:** Автоматическое создание схем таблиц и надежное хранение данных с защитой от дублей (SHA-256 hashing).
* **OCR Support:** Опциональное извлечение текста с изображений с помощью Tesseract OCR.
* **Cloudflare Bypass:** Реализованы механизмы маскировки браузера и повторных попыток (retries) для обхода систем защиты.
* **Live Dashboard:** Встроенный в терминал мониторинг статистики в реальном времени.

## 🛠 Технологический стек
* **Core:** Python 3.10+
* **Browser Automation:** Playwright (Chromium)
* **Networking:** httpx (Async HTTP Client)
* **Database:** Supabase (PostgreSQL)
* **Image Processing:** Pillow (PIL)
* **Data Export:** Pandas & Openpyxl (Excel)

## 📋 Требования
Для работы OCR необходимо установить Tesseract в систему:
```bash
# Ubuntu
sudo apt install tesseract-ocr
# macOS
brew install tesseract