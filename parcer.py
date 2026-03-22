import os
import sys
import re
import json
import time
import hashlib
import random
import logging
import threading
import asyncio
from typing import List, Dict, Any, Optional, Set
from io import BytesIO
from dataclasses import dataclass

import httpx
import pandas as pd
from PIL import Image
from dotenv import load_dotenv

try:
    import pytesseract
except ImportError:
    pytesseract = None

from playwright.async_api import async_playwright, Page

# Загружаем ключи из .env
load_dotenv()

# Настройки Supabase
SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_SERVICE_KEY = os.getenv('SUPABASE_SERVICE_KEY')

if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
    print("❌ ОШИБКА: Не найдены ключи Supabase в .env файле!")
    sys.exit(1)

SUPABASE_REST_BASE = SUPABASE_URL.rstrip('/') + '/rest/v1'
SUPABASE_RPC = SUPABASE_REST_BASE + '/rpc/exec_sql'

# Настройки парсера
MIN_WIDTH = 400
MIN_HEIGHT = 0
MAX_ASPECT_RATIO = 3.0
MIN_ASPECT_RATIO = 0.3
REQUEST_TIMEOUT = 30
MIN_DELAY = 1.0
MAX_DELAY = 2.5
MAX_RETRIES = 3

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.StreamHandler(),
                              logging.FileHandler('cf_graphics_scraper.log', encoding='utf-8')])
logger = logging.getLogger('cf_scraper')

recent_errors = []

def log_error(msg: str):
    logger.error(msg)
    recent_errors.append(msg)
    if len(recent_errors) > 3:
        recent_errors.pop(0)

@dataclass
class ParseStats:
    name: str
    found: int = 0
    inserted: int = 0
    too_small: int = 0
    duplicates: int = 0
    unreachable: int = 0
    invalid_format: int = 0
    bad_aspect: int = 0
    no_image_url: int = 0
    activity: str = 'в очереди...'

    @property
    def total_rejected(self) -> int:
        return self.too_small + self.duplicates + self.unreachable + self.invalid_format + self.bad_aspect + self.no_image_url

    @property
    def acceptance_rate(self) -> float:
        if self.found == 0:
            return 0.0
        return (self.inserted / self.found) * 100


def clean_text(s: Optional[str]) -> str:
    if not s:
        return ''
    t = str(s).replace('\r', ' ').replace('\n', ' ').strip()
    return re.sub(r'\s{2,}', ' ', t).strip()


def number_to_word(num_str: str) -> str:
    mapping = {'0': 'zero', '1': 'first', '2': 'second', '3': 'third', '4': 'fourth', '5': 'fifth', '6': 'sixth',
               '7': 'seventh', '8': 'eighth', '9': 'ninth'}
    return mapping.get(num_str, num_str)


def slugify(keyword: str) -> str:
    s = keyword.lower()
    s = re.sub(r'[^a-z0-9]', '_', s)
    s = re.sub(r'_+', '_', s).strip('_')
    if s and s[0].isdigit():
        s = number_to_word(s[0]) + '_' + s[1:]
    return f"cf_{s}" if s else 'cf_graphics_products'


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode('utf-8')).hexdigest()


def supabase_headers() -> Dict[str, str]:
    return {'apikey': SUPABASE_SERVICE_KEY, 'Authorization': f'Bearer {SUPABASE_SERVICE_KEY}',
            'Content-Type': 'application/json', 'Accept': 'application/json'}


async def supabase_ensure_table(client: httpx.AsyncClient, table: str):
    sql = f"""
    CREATE EXTENSION IF NOT EXISTS pgcrypto;
    CREATE TABLE IF NOT EXISTS public.{table} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        keyword text,
        title text,
        description text,
        image_url text,
        sha256 text UNIQUE,
        width integer,
        height integer,
        alt_text text,
        annotation jsonb,
        ocr_text text,
        pin_url text UNIQUE,
        created_at timestamptz DEFAULT now(),
        status text DEFAULT 'new',
        final_title text,
        final_desc text,
        video_link text,
        final_alt_text text,
        final_pin_url text
    );
    CREATE UNIQUE INDEX IF NOT EXISTS {table}_sha256_idx ON public.{table} (sha256);
    CREATE INDEX IF NOT EXISTS {table}_keyword_idx ON public.{table} (keyword);
    CREATE INDEX IF NOT EXISTS {table}_pin_url_idx ON public.{table} (pin_url);

    NOTIFY pgrst, 'reload schema';
    """
    try:
        r = await client.post(SUPABASE_RPC, json={'query': sql}, headers=supabase_headers(), timeout=REQUEST_TIMEOUT)
        if r.status_code not in [200, 201, 204]:
            log_error(f'Ошибка SQL при создании таблицы {table}: {r.text}')
        else:
            await asyncio.sleep(2.0)
    except Exception as e:
        log_error(f'Системная ошибка БД (создание таблицы): {e}')


async def supabase_check_exists(client: httpx.AsyncClient, table: str, product_url: str) -> bool:
    params = {'select': 'id', 'pin_url': f'eq.{product_url}'}
    try:
        r = await client.get(f'{SUPABASE_REST_BASE}/{table}', headers=supabase_headers(), params=params,
                             timeout=REQUEST_TIMEOUT)
        if r.status_code in [200, 206]:
            return len(r.json()) > 0
    except Exception:
        pass
    return False


async def supabase_check_sha(client: httpx.AsyncClient, table: str, sha: str) -> bool:
    params = {'select': 'id', 'sha256': f'eq.{sha}'}
    try:
        r = await client.get(f'{SUPABASE_REST_BASE}/{table}', headers=supabase_headers(), params=params,
                             timeout=REQUEST_TIMEOUT)
        if r.status_code in [200, 206]:
            return len(r.json()) > 0
    except Exception:
        pass
    return False


async def supabase_insert(client: httpx.AsyncClient, table: str, row: Dict[str, Any]) -> Optional[Any]:
    headers = supabase_headers().copy()
    headers['Prefer'] = 'resolution=ignore-duplicates,return=representation'
    try:
        r = await client.post(f'{SUPABASE_REST_BASE}/{table}', headers=headers, json=row, timeout=REQUEST_TIMEOUT)
        if r.status_code in [200, 201]:
            return r.json()
        else:
            log_error(f"БД отклонила запись! Код {r.status_code}: {r.text[:100]}")
            return None
    except Exception as e:
        log_error(f"Нет связи с БД при сохранении: {e}")
        return None


def validate_image_size(image_bytes: bytes, stats: ParseStats) -> Optional[tuple]:
    try:
        with Image.open(BytesIO(image_bytes)) as im:
            width, height = im.size
            if width < MIN_WIDTH:
                stats.too_small += 1
                return None
            if MIN_HEIGHT > 0 and height < MIN_HEIGHT:
                stats.too_small += 1
                return None
            aspect_ratio = width / height if height > 0 else 0
            if aspect_ratio < MIN_ASPECT_RATIO or aspect_ratio > MAX_ASPECT_RATIO:
                stats.bad_aspect += 1
                return None
            return (width, height)
    except Exception:
        stats.invalid_format += 1
        return None


async def extract_product_data(page: Page, product_url: str) -> Dict[str, Any]:
    title = description = image_url = ''
    try:
        await page.goto(product_url, timeout=60000)

        try:
            await page.wait_for_function(
                "() => document.querySelector('h1') !== null || document.querySelector('img') !== null",
                timeout=60000
            )
        except Exception:
            pass

        await asyncio.sleep(2.0)
        await page.evaluate("window.scrollBy(0, document.body.scrollHeight / 2)")
        await asyncio.sleep(1.0)

        html_content = await page.content()

        # === НОВЫЙ БЛОК: ИЩЕМ ОПИСАНИЕ ТОВАРА ===
        desc_match = re.search(r'property="og:description"\s+content="([^"]+)"', html_content)
        if desc_match:
            description = desc_match.group(1)
        if not description:
            desc_match = re.search(r'name="description"\s+content="([^"]+)"', html_content)
            if desc_match:
                description = desc_match.group(1)
        # ========================================

        next_data_match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.+?)</script>', html_content)
        if next_data_match:
            try:
                json_data = json.loads(next_data_match.group(1))
                json_str = json.dumps(json_data)
                urls = re.findall(r'https://[^"\'\s]+(?:product|uploads|graphics)[^"\'\s]+\.(?:jpg|jpeg|png|webp)',
                                  json_str)
                if urls:
                    image_url = urls[0]
            except:
                pass

        if not image_url:
            og_match = re.search(r'property="og:image"\s+content="([^"]+)"', html_content)
            if og_match:
                image_url = og_match.group(1)

        if not image_url:
            potential_urls = re.findall(r'https://[^"\'\s]+(?:product|image|preview)[^"\'\s]+\.(?:jpg|jpeg|png|webp)',
                                        html_content)
            if potential_urls:
                image_url = potential_urls[0]

        h1 = page.locator('h1')
        if await h1.count() > 0:
            title = await h1.first.inner_text()

        return {
            'title': clean_text(title),
            'description': clean_text(description), # <-- ТЕПЕРЬ ОПИСАНИЕ БУДЕТ СОХРАНЯТЬСЯ
            'image_url': image_url or '',
            'alt_text': clean_text(title),
            'product_url': product_url
        }
    except Exception as e:
        logger.debug(f'Ошибка парсинга {product_url}: {e}')
        return {}


def print_status(stats: ParseStats):
    os.system('cls' if os.name == 'nt' else 'clear')
    print('====================================================================================================')
    print('               CREATIVE FABRICA SCRAPER 🎨 (АВТОНОМНЫЙ СЕРВЕРНЫЙ ЗАПУСК)')
    print('====================================================================================================')
    acceptance = f'{stats.acceptance_rate:.1f}%' if stats.found > 0 else '0%'
    print(f'🔗 {stats.name[:30]:30} | Найдено: {stats.found:4d} | Сохранено: {stats.inserted:4d} | Успех: {acceptance:6}')
    print(
        f'   БРАК: {stats.total_rejected:4d} (Не скачалось: {stats.unreachable}, Маленькие: {stats.too_small}, Дубли: {stats.duplicates}, Нет фото: {stats.no_image_url})')
    print(f'   Статус: {stats.activity}')

    if recent_errors:
        print('----------------------------------------------------------------------------------------------------')
        print('❗ ПОСЛЕДНИЕ ОШИБКИ БАЗЫ ДАННЫХ (Supabase):')
        for err in recent_errors:
            print(f"   {err}")
    print('====================================================================================================')


def start_status_thread(stats: ParseStats):
    def loop():
        while True:
            print_status(stats)
            time.sleep(2)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


async def process_product_worker(semaphore: asyncio.Semaphore, client_http: httpx.AsyncClient, page_factory,
                                 product_url: str,
                                 table: str, keyword: str, stats: ParseStats, seen_local: Set[str],
                                 results_acc: List[Dict[str, Any]], enable_ocr: bool):
    async with semaphore:
        try:
            if product_url in seen_local or await supabase_check_exists(client_http, table, product_url):
                seen_local.add(product_url)
                stats.duplicates += 1
                return

            page = await page_factory()
            data = await extract_product_data(page, product_url)

            image_url = data.get('image_url', '')

            # ---------------- ТАРАН CLOUDFLARE ----------------
            image_bytes = None
            if image_url and image_url not in seen_local:
                for attempt in range(MAX_RETRIES):
                    try:
                        resp = await page.goto(image_url, timeout=REQUEST_TIMEOUT * 1000)
                        if resp and resp.ok:
                            image_bytes = await resp.body()
                            break
                    except Exception:
                        await asyncio.sleep(0.4 * (attempt + 1))
            # --------------------------------------------------------------

            try:
                await page.close()
            except:
                pass

            if not image_url:
                stats.no_image_url += 1
                return

            if image_url in seen_local:
                stats.duplicates += 1
                return

            if not image_bytes:
                stats.unreachable += 1
                return

            size_result = validate_image_size(image_bytes, stats)
            if not size_result:
                return

            real_width, real_height = size_result
            sha = sha256_hex(image_url)

            exists = await supabase_check_sha(client_http, table, sha)
            if exists:
                seen_local.add(image_url)
                stats.duplicates += 1
                return

            ocr_text = ''
            if enable_ocr and pytesseract:
                try:
                    with Image.open(BytesIO(image_bytes)) as im:
                        ocr_text = clean_text(pytesseract.image_to_string(im.convert('RGB')))
                except Exception:
                    pass

            # ФОРМИРУЕМ ДАННЫЕ ДЛЯ УНИКАЛИЗАЦИИ
            row = {
                'keyword': keyword,
                'title': data.get('title', ''),
                'description': data.get('description', ''),
                'image_url': image_url,
                'sha256': sha,
                'width': real_width,
                'height': real_height,
                'alt_text': data.get('alt_text', ''),
                'annotation': {},
                'ocr_text': ocr_text,
                'pin_url': product_url,
                'status': 'new'
            }

            ins = await supabase_insert(client_http, table, row)
            if ins is not None:
                seen_local.add(image_url)
                results_acc.append(row)
                stats.inserted += 1
                stats.activity = f'✓ {real_width}x{real_height}px'
            else:
                stats.duplicates += 1

        except Exception as e:
            logger.debug(f'Ошибка обработки {product_url}: {e}')


async def collect_product_urls(context, target_url: str, limit: Optional[int], stats: ParseStats) -> List[str]:
    page = await context.new_page()
    urls = set()
    try:
        await page.goto(target_url, timeout=120000, wait_until='domcontentloaded')
        stats.activity = 'сбор товаров...'
        no_change_count = 0

        while True:
            # Ищем только товары (пропуская шрифты)
            arr = await page.evaluate(
                "() => Array.from(document.querySelectorAll('a')).map(a => a.href).filter(h => h && h.includes('/product/') && !h.includes('#') && !h.includes('review'))"
            )
            before = len(urls)
            for u in arr: urls.add(u.split('?', 1)[0])
            after = len(urls)

            if after > before:
                no_change_count = 0
                stats.found = after
                stats.activity = f'собрано {after} товаров...'
            else:
                no_change_count += 1

            # Скроллим вниз
            await page.evaluate('() => window.scrollBy(0, document.body.scrollHeight)')
            await asyncio.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

            # Переходим на след. страницу, если скролл закончился
            if no_change_count == 5:
                try:
                    next_url = await page.evaluate(
                        "() => { const el = document.querySelector('a[rel=\"next\"]'); return el ? el.href : null; }")
                    if next_url:
                        stats.activity = 'переход на след. страницу...'
                        await page.goto(next_url, timeout=60000, wait_until='domcontentloaded')
                        await asyncio.sleep(2.0)
                        no_change_count = 0
                except Exception:
                    pass

            if limit and len(urls) >= limit: break
            if no_change_count >= 12: break

        return list(urls)
    except Exception as e:
        logger.error(f"Ошибка сбора ссылок: {e}")
        return list(urls)
    finally:
        try:
            await page.close()
        except:
            pass


async def run(target_url: str, table_name: str, workers: int, enable_ocr: bool, limit: Optional[int]):
    table = slugify(table_name)
    stats = ParseStats(name=table_name)
    start_status_thread(stats)

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client_http:
        async with async_playwright() as pw:
            
            # --- СЕРВЕРНЫЙ РЕЖИМ (headless=True) ---
            browser = await pw.chromium.launch(headless=False, args=['--no-sandbox', '--disable-setuid-sandbox'])
            
            # Создаем таблицу
            await supabase_ensure_table(client_http, table)

            context = await browser.new_context(viewport={'width': 1920, 'height': 1080})
            
            # Маскируем парсер
            await context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")

            stats.activity = 'сбор URL...'
            product_urls = await collect_product_urls(context, target_url, limit, stats)

            stats.activity = 'обработка...'
            semaphore = asyncio.Semaphore(workers)
            results_acc = []
            seen_local = set()
            tasks = []

            async def page_factory():
                return await context.new_page()

            target_urls = product_urls[:limit] if limit else product_urls

            for url in target_urls:
                task = asyncio.create_task(
                    process_product_worker(semaphore, client_http, page_factory, url, table, table_name, stats, seen_local,
                                           results_acc, enable_ocr))
                tasks.append(task)

            await asyncio.gather(*tasks)
            stats.activity = '✓ завершено'

            # Сохранение в Excel
            if results_acc:
                df = pd.DataFrame(results_acc)
                df.to_excel(f'{table}.xlsx', index=False, engine='openpyxl')

            try:
                await context.close()
            except:
                pass

            print_status(stats)
            await browser.close()


def main():
    print('====================================================================================================')
    print('🚀 АВТОНОМНЫЙ ЗАПУСК НА СЕРВЕРЕ (Прямая ссылка)')
    print('====================================================================================================')
    
    # ====================================================================================================
    # ⚙️ ТВОИ НАСТРОЙКИ (Меняй эти значения перед каждым новым запуском)
    # ====================================================================================================
    TARGET_URL = "https://www.creativefabrica.com/search/?query=mother%27s+day&type=Laser+Cutting&page=1" 
    TABLE_NAME = "laser_mother" # Скрипт сам добавит cf_ (будет cf_mothers_day в базе)
    WORKERS = 4                # Количество потоков
    ENABLE_OCR = False         # OCR выключен для снижения нагрузки на сервер
    LIMIT = None               # None = собрать вообще всё, что найдет
    # ====================================================================================================

    try:
        asyncio.run(run(TARGET_URL, TABLE_NAME, WORKERS, ENABLE_OCR, LIMIT))
    except KeyboardInterrupt:
        print('\n⚠ Прервано пользователем')


if __name__ == '__main__':
    main()
