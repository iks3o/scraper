import argparse
import os
import time
from typing import Literal, Optional

import psycopg2
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()

# Jeśli w darmowym planie zabraknie dziennego limitu dla 2.5-flash,
# zmień poniższą stałą na "gemini-2.5-flash-lite"
MODEL_NAME = "gemini-2.5-flash"

MediaStatus = Literal["na_dzialce", "w_drodze", "brak", "nieznane"]
PlotType = Literal[
    "budowlana",
    "budowlano_rolna",
    "rolna",
    "rekreacyjna",
    "lesna",
    "inwestycyjna",
    "nieznane",
]


class PlotAnalysis(BaseModel):
    typ_dzialki: PlotType = Field(
        description="Główne przeznaczenie działki według opisu/MPZP/WZ."
    )
    prad: MediaStatus = Field(
        description="Status prądu. Jeśli brak wzmianki w opisie, wpisz 'nieznane'."
    )
    woda: MediaStatus = Field(
        description="Status wody (wodociąg/studnia). Jeśli brak wzmianki, wpisz 'nieznane'."
    )
    kanalizacja: MediaStatus = Field(
        description="Status kanalizacji sieciowej. Jeśli brak wzmianki, wpisz 'nieznane'."
    )
    gaz: MediaStatus = Field(
        description="Status gazu. Jeśli brak wzmianki, wpisz 'nieznane'."
    )
    zalesiona: bool = Field(
        description="TRUE jeśli działka jest zalesiona, mocno zadrzewiona, porośnięta samosiejkami lub wymaga wycinki."
    )
    linia_wn: bool = Field(
        description="TRUE jeśli przez działkę lub tuż nad nią przebiega linia wysokiego lub średniego napięcia albo stoi na niej słup energetyczny."
    )
    inne_haczyki: bool = Field(
        description=(
            "TRUE jeśli opis zdradza poważne wady obniżające cenę: brak drogi/dojazdu, "
            "teren podmokły lub zalewowy, licytacja komornicza, sprzedaż udziału zamiast całej działki, "
            "brak możliwości zabudowy, działka skrajnie wąska lub o dużym spadku."
        )
    )
    wady_opis: Optional[str] = Field(
        default=None,
        description="Krótka lista konkretnych wad po przecinku (max 150 znaków) lub null, jeśli brak.",
    )
    podsumowanie: str = Field(
        description="Jedno konkretne zdanie po polsku: co to za działka i czy ma haczyk (max 200 znaków)."
    )
    nr_dzialki: Optional[str] = Field(
        default=None,
        description="Numer ewidencyjny działki jeśli podany w opisie (np. '123/4'), w przeciwnym razie null.",
    )
    obreb: Optional[str] = Field(
        default=None,
        description="Nazwa obrębu lub miejscowości jeśli podana przy numerze działki, w przeciwnym razie null.",
    )


SYSTEM_PROMPT = """Jesteś analitykiem rynku działek w Polsce. Czytasz surowe ogłoszenie z popularnego serwisu ogłoszeniowego lub Otodom i wyciągasz wyłącznie fakty.
Zasady:
1. Nie zgaduj. Jeśli o jakimś medium nie ma słowa w tekście, ustaw 'nieznane' (nie wpisuj 'brak', chyba że ogłoszenie wprost mówi o braku).
2. 'prąd/woda przy granicy', 'w drodze', 'w ulicy' -> ustaw 'w_drodze'.
3. 'skrzynka na działce', 'przyłącze na działce', 'uzbrojona w prąd' -> ustaw 'na_dzialce'.
4. Zwracaj szczególną uwagę na eufemizmy: 'działka leśna', 'klimatyczny zagajnik', 'samosiejki do uporządkowania' = zalesiona: true; 'linia energetyczna', 'słup na skraju', 'strefa ochronna linii' = linia_wn: true.
5. Odpowiadaj krótko i rzeczowo po polsku."""


def analyze_offer(client: genai.Client, raw_details: str) -> PlotAnalysis:
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=f"Przeanalizuj poniższe ogłoszenie działki:\n\n{raw_details[:5500]}",
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=PlotAnalysis,
                    temperature=0.0,
                ),
            )
            return PlotAnalysis.model_validate_json(response.text)
        except Exception as exc:
            if "429" in str(exc) and attempt < 2:
                print("Limit zapytań API (429) — czekam 35 sekund i ponawiam...")
                time.sleep(35)
                continue
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=40, help="Ile ofert przeanalizować w paczce")
    args = parser.parse_args()

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Brak zmiennej GEMINI_API_KEY w pliku .env")

    client = genai.Client(api_key=api_key)

    conn = psycopg2.connect(
        host=os.getenv("DB_HOST"),
        port=os.getenv("DB_PORT"),
        dbname=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASS"),
    )
    cur = conn.cursor()

    cur.execute("""
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_typ_dzialki TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_prad TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_woda TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_kanalizacja TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_gaz TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_zalesiona BOOLEAN;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_linia_wn BOOLEAN;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_inne_haczyki BOOLEAN;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_wady_opis TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_podsumowanie TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_nr_dzialki TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_obreb TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_status TEXT;
        ALTER TABLE real_estate ADD COLUMN IF NOT EXISTS ai_analyzed_at TIMESTAMP;
    """)
    conn.commit()

    cur.execute("""
        SELECT id, raw_details
        FROM real_estate
        WHERE details_status = 'ok'
          AND is_active = TRUE
          AND raw_details IS NOT NULL
          AND ai_status IS NULL
        ORDER BY details_scraped_at DESC
        LIMIT %s;
    """, (args.limit,))
    rows = cur.fetchall()

    print(f"Znaleziono {len(rows)} ofert do analizy AI (limit={args.limit}).")
    if not rows:
        cur.close()
        conn.close()
        return

    ok_count = 0
    consecutive_errors = 0

    for idx, (offer_id, raw_details) in enumerate(rows, start=1):
        print(f"[{idx}/{len(rows)}] Analiza ID={offer_id}")
        try:
            result = analyze_offer(client, raw_details)
            cur.execute("""
                UPDATE real_estate
                SET ai_typ_dzialki = %s,
                    ai_prad = %s,
                    ai_woda = %s,
                    ai_kanalizacja = %s,
                    ai_gaz = %s,
                    ai_zalesiona = %s,
                    ai_linia_wn = %s,
                    ai_inne_haczyki = %s,
                    ai_wady_opis = %s,
                    ai_podsumowanie = %s,
                    ai_nr_dzialki = %s,
                    ai_obreb = %s,
                    ai_status = 'ok',
                    ai_analyzed_at = NOW()
                WHERE id = %s;
            """, (
                result.typ_dzialki,
                result.prad,
                result.woda,
                result.kanalizacja,
                result.gaz,
                result.zalesiona,
                result.linia_wn,
                result.inne_haczyki,
                result.wady_opis,
                result.podsumowanie,
                result.nr_dzialki,
                result.obreb,
                offer_id,
            ))
            conn.commit()
            ok_count += 1
            consecutive_errors = 0

        except Exception as exc:
            print(f"Błąd AI dla ID={offer_id}: {exc}")
            conn.rollback()
            consecutive_errors += 1
            if consecutive_errors >= 3:
                print("3 błędy API z rzędu (np. wyczerpany limit dzienny) — przerywam paczkę na dziś.")
                break

        # 6 sekund odstępu = max 10 zapytań na minutę
        if idx < len(rows):
            time.sleep(6.0)

    print(f"Zakończono analizę AI. Przeanalizowano poprawnie: {ok_count}/{len(rows)}.")
    cur.close()
    conn.close()


if __name__ == "__main__":
    main()