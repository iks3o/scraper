import sys
import time
import random
import requests
import os
import psycopg2
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

if len(sys.argv) < 4:
    print("Podaj link, liczbę stron i miasto!")
    sys.exit(1)

baza_url = sys.argv[1]
pagenumber = int(sys.argv[2])
city = sys.argv[3]

# tak jestem czlowiekiem! :)
headers = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36'
}


def scraping(url):
    answer = requests.get(url, headers=headers, timeout=20)
    answer.raise_for_status()
    return BeautifulSoup(answer.content, 'lxml')


def getplot(zupka):
    return zupka.find_all('div', attrs={"data-cy": "l-card"})


def scrapingplot(div):
    title = div.find(attrs={"data-testid": "ad-card-title"}).text.strip()
    link = div.find(attrs={"data-testid": "card-title-link"})['href']
    price = div.find(attrs={"data-testid": "ad-price"}).text.strip()
    locationdate = div.find(attrs={"data-testid": "location-date"}).text.strip()

    try:
        location = div.find(attrs={"data-testid": "location-date"})
        box = location.find_next_sibling('div')
        sizeandppm = box.text.strip()
    except AttributeError:
        sizeandppm = "Brak danych"

    return {
        "title": title,
        "link": link,
        "price": price,
        "locationdate": locationdate,
        "sizeandppm": sizeandppm
    }


###############
#    MAIN     #
###############

allplots = []
seen_links = set()
scrape_ok = True
reached_end = False

for page in range(1, pagenumber + 1):
    print(f"Pobieram stronę numer: {page} z {pagenumber} dla adresu: {baza_url}")

    url = (
        f"{baza_url}?page={page}"
        "&search%5Bdist%5D=30"
        "&search%5Bfilter_float_m%3Afrom%5D=1000"
        "&search%5Bfilter_float_m%3Ato%5D=2000"
    )

    try:
        zupka = scraping(url)
    except requests.RequestException as e:
        print(f"Błąd pobierania strony {page}: {e}")
        scrape_ok = False
        break

    divelements = getplot(zupka)
    if not divelements:
        if page == 1:
            print("Brak ogłoszeń już na 1. stronie — możliwa blokada lub zmiana HTML.")
            scrape_ok = False
        else:
            print(f"Brak ogłoszeń na stronie {page} — koniec wyników.")
            reached_end = True
        break

    new_on_page = 0
    for div in divelements:
        try:
            oneplot = scrapingplot(div)
            if oneplot["link"] not in seen_links:
                seen_links.add(oneplot["link"])
                allplots.append(oneplot)
                new_on_page += 1
        except AttributeError:
            pass

    if new_on_page == 0:
        print(f"Strona {page} nie przyniosła nowych linków — koniec wyników.")
        reached_end = True
        break

    if page < pagenumber:
        woo = random.uniform(10.0, 15.0)
        time.sleep(woo)

conn = None
try:
    conn = psycopg2.connect(
        host=os.getenv("DB_HOST"),
        port=os.getenv("DB_PORT"),
        dbname=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASS")
    )
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS real_estate (
            id SERIAL PRIMARY KEY,
            link TEXT UNIQUE,
            title TEXT,
            price TEXT,
            location_date TEXT,
            size_and_ppm TEXT,
            city TEXT,
            scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expired_at TIMESTAMP
        );
    """)

    cur.execute("""
        ALTER TABLE real_estate
            ADD COLUMN IF NOT EXISTS city TEXT,
            ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE,
            ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            ADD COLUMN IF NOT EXISTS expired_at TIMESTAMP;
    """)

    insert_query = """
        INSERT INTO real_estate (
            link, title, price, location_date, size_and_ppm, city, last_seen_at, is_active
        )
        VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, TRUE)
        ON CONFLICT (link) DO UPDATE
        SET
            city = COALESCE(real_estate.city, EXCLUDED.city),
            last_seen_at = CURRENT_TIMESTAMP,
            is_active = TRUE,
            expired_at = NULL;
    """

    for item in allplots:
        cur.execute(insert_query, (
            item.get('link'),
            item.get('title'),
            item.get('price'),
            item.get('locationdate'),
            item.get('sizeandppm'),
            city
        ))

    expired_count = 0
    if scrape_ok and reached_end and len(allplots) > 0:
        cur.execute("""
            UPDATE real_estate
            SET
                is_active = FALSE,
                expired_at = COALESCE(expired_at, CURRENT_TIMESTAMP)
            WHERE city = %s
              AND is_active = TRUE
              AND last_seen_at < CURRENT_TIMESTAMP - INTERVAL '2 days';
        """, (city,))
        expired_count = cur.rowcount

    conn.commit()
    cur.close()
    conn.close()
    print(f"Zapisano/odświeżono {len(allplots)} ogłoszeń dla {city}. Oznaczono jako wygasłe: {expired_count}.")

    if not scrape_ok:
        sys.exit(1)

except Exception as e:
    if conn:
        conn.rollback()
        conn.close()
    print(f"Błąd przy zapisie do bazy: {e}")
    sys.exit(1)