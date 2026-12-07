import argparse
import json
import os
import time
from typing import Literal, Optional

import psycopg2
import requests
from dotenv import load_dotenv
from pydantic import BaseModel, Field, model_validator

load_dotenv()

GROQ_MODELS = [
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
]

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-3.5-flash-lite",
]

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

    @model_validator(mode="after")
    def enforce_defect_consistency(self) -> "PlotAnalysis":
        if self.wady_opis:
            opis_lower = self.wady_opis.lower()
            if any(w in opis_lower for w in ("drzew", "las", "leśn", "zalesi", "samosiej", "wycink")):
                self.zalesiona = True
            if any(w in opis_lower for w in ("słup", "linia", "napięci", "energetyczn")):
                self.linia_wn = True
            if not (self.zalesiona or self.linia_wn):
                self.inne_haczyki = True
        return self


GEMINI_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "typ_dzialki": {
            "type": "STRING",
            "enum": [
                "budowlana",
                "budowlano_rolna",
                "rolna",
                "rekreacyjna",
                "lesna",
                "inwestycyjna",
                "nieznane",
            ],
        },
        "prad": {"type": "STRING", "enum": ["na_dzialce", "w_drodze", "brak", "nieznane"]},
        "woda": {"type": "STRING", "enum": ["na_dzialce", "w_drodze", "brak", "nieznane"]},
        "kanalizacja": {"type": "STRING", "enum": ["na_dzialce", "w_drodze", "brak", "nieznane"]},
        "gaz": {"type": "STRING", "enum": ["na_dzialce", "w_drodze", "brak", "nieznane"]},
        "zalesiona": {"type": "BOOLEAN"},
        "linia_wn": {"type": "BOOLEAN"},
        "inne_haczyki": {"type": "BOOLEAN"},
        "wady_opis": {"type": "STRING", "nullable": True},
        "podsumowanie": {"type": "STRING"},
        "nr_dzialki": {"type": "STRING", "nullable": True},
        "obreb": {"type": "STRING", "nullable": True},
    },
    "required": [
        "typ_dzialki",
        "prad",
        "woda",
        "kanalizacja",
        "gaz",
        "zalesiona",
        "linia_wn",
        "inne_haczyki",
        "podsumowanie",
    ],
}

SYSTEM_PROMPT = """Jesteś analitykiem rynku działek w Polsce. Czytasz surowe ogłoszenie z popularnego serwisu ogłoszeniowego lub Otodom i wyciągasz wyłącznie fakty.
Zasady:
1. Nie zgaduj. Jeśli o jakimś medium nie ma słowa w tekście, ustaw 'nieznane' (nie wpisuj 'brak', chyba że ogłoszenie wprost mówi o braku).
2. 'prąd/woda przy granicy', 'w drodze', 'w ulicy' -> ustaw 'w_drodze'.
3. 'skrzynka na działce', 'przyłącze na działce', 'uzbrojona w prąd' -> ustaw 'na_dzialce'.
4. Zwracaj szczególną uwagę na eufemizmy: 'działka leśna', 'klimatyczny zagajnik', 'porosły drzewa', 'samosiejki do uporządkowania' = zalesiona: true; 'linia energetyczna', 'słup na skraju', 'strefa ochronna linii' = linia_wn: true.
5. Spójność wad: jeśli wpisujesz coś w 'wady_opis', odpowiednia flaga ('zalesiona', 'linia_wn' lub 'inne_haczyki') MUSI być ustawiona na true. Jeśli brak jakichkolwiek wad, ustaw wszystkie te trzy flagi na false, a 'wady_opis' na null.
6. Odpowiadaj krótko i rzeczowo po polsku."""


def analyze_with_groq(api_key: str, raw_details: str) -> PlotAnalysis:
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    groq_system_prompt = f"""{SYSTEM_PROMPT}

Zwróć odpowiedź WYŁĄCZNIE jako płaski obiekt JSON (bez zagnieżdżania w 'properties') dokładnie według tych reguł i typów:
{{
  "typ_dzialki": "budowlana | budowlano_rolna | rolna | rekreacyjna | lesna | inwestycyjna | nieznane",
  "prad": "na_dzialce | w_drodze | brak | nieznane",
  "woda": "na_dzialce | w_drodze | brak | nieznane",
  "kanalizacja": "na_dzialce | w_drodze | brak | nieznane",
  "gaz": "na_dzialce | w_drodze | brak | nieznane",
  "zalesiona": "boolean — TRUE jeśli działka jest zalesiona, mocno zadrzewiona, porośnięta drzewami/samosiejkami lub wymaga wycinki",
  "linia_wn": "boolean — TRUE jeśli przez działkę lub nad nią przebiega linia wysokiego/średniego napięcia lub stoi na niej słup",
  "inne_haczyki": "boolean — TRUE jeśli są inne poważne wady (brak drogi/dojazdu, teren podmokły/zalewowy, sprzedaż udziału, brak możliwości zabudowy, licytacja, duży spadek). Zadrzewienie i linie WN oznaczaj w ich własnych polach, a nie tutaj",
  "wady_opis": "string lub null — krótka lista wykrytych wad (np. drzewa do wycinki, brak dojazdu) max 150 znaków, albo null jeśli brak jakichkolwiek wad",
  "podsumowanie": "string — jedno konkretne zdanie po polsku: co to za działka i czy ma haczyk (max 200 znaków)",
  "nr_dzialki": "string lub null",
  "obreb": "string lub null"
}}"""

    last_error = None
    for model_name in GROQ_MODELS:
        payload = {
            "model": model_name,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": groq_system_prompt},
                {
                    "role": "user",
                    "content": f"Przeanalizuj poniższe ogłoszenie działki:\n\n{raw_details[:5500]}",
                },
            ],
        }
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        if resp.ok:
            data = resp.json()
            raw_json = data["choices"][0]["message"]["content"]
            parsed = json.loads(raw_json)
            if "properties" in parsed and isinstance(parsed["properties"], dict):
                parsed = parsed["properties"]
            print(f"  -> Sukces z Groq ({model_name})")
            return PlotAnalysis.model_validate(parsed)

        last_error = f"Groq {model_name} -> HTTP {resp.status_code}: {resp.text[:200]}"
        print(f"  -> Pomijam Groq {model_name} (HTTP {resp.status_code})...")
        time.sleep(1)

    raise RuntimeError(last_error)


def analyze_with_gemini(api_key: str, raw_details: str) -> PlotAnalysis:
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [
            {
                "parts": [
                    {
                        "text": f"Przeanalizuj poniższe ogłoszenie działki:\n\n{raw_details[:5500]}"
                    }
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
        },
    }

    last_error = None
    for model_name in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        resp = requests.post(url, json=payload, timeout=60)

        if resp.ok:
            data = resp.json()
            raw_json = data["candidates"][0]["content"]["parts"][0]["text"]
            print(f"  -> Sukces z Gemini ({model_name})")
            return PlotAnalysis.model_validate_json(raw_json)

        last_error = f"Gemini {model_name} -> HTTP {resp.status_code}: {resp.text[:200]}"
        if resp.status_code in (404, 429, 503):
            print(f"  -> Pomijam Gemini {model_name} (HTTP {resp.status_code})...")
            time.sleep(1)
            continue

        raise RuntimeError(last_error)

    raise RuntimeError(last_error)


def analyze_offer(groq_key: Optional[str], gemini_key: Optional[str], raw_details: str) -> PlotAnalysis:
    errors = []

    if groq_key:
        try:
            return analyze_with_groq(groq_key, raw_details)
        except Exception as exc:
            errors.append(str(exc))
            print("  -> Groq niedostępny, przełączam na zapasowe Gemini...")

    if gemini_key:
        try:
            return analyze_with_gemini(gemini_key, raw_details)
        except Exception as exc:
            errors.append(str(exc))

    raise RuntimeError(" | ".join(errors))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=40, help="Ile ofert przeanalizować w paczce")
    args = parser.parse_args()

    groq_key = os.getenv("GROQ_API_KEY")
    gemini_key = os.getenv("GEMINI_API_KEY")

    if not groq_key and not gemini_key:
        raise RuntimeError("Brak zmiennej GROQ_API_KEY oraz GEMINI_API_KEY w pliku .env")

    conn = psycopg2.connect(
        host=os.getenv("DB_HOST"),
        port=os.getenv("DB_PORT"),
        dbname=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASS"),
    )
    cur = conn.cursor()

    cur.execute("""
        SELECT r.id, r.raw_details
        FROM real_estate r
        LEFT JOIN real_estate_ai a ON r.id = a.offer_id
        WHERE r.details_status = 'ok'
          AND r.is_active = TRUE
          AND r.raw_details IS NOT NULL
          AND a.offer_id IS NULL
        ORDER BY r.details_scraped_at DESC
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
            result = analyze_offer(groq_key, gemini_key, raw_details)
            cur.execute("""
                INSERT INTO real_estate_ai (
                    offer_id,
                    analyzed_at,
                    typ_dzialki,
                    prad,
                    woda,
                    kanalizacja,
                    gaz,
                    zalesiona,
                    linia_wn,
                    inne_haczyki,
                    wady_opis,
                    podsumowanie,
                    nr_dzialki,
                    obreb
                )
                VALUES (%s, NOW(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (offer_id) DO UPDATE SET
                    analyzed_at = EXCLUDED.analyzed_at,
                    typ_dzialki = EXCLUDED.typ_dzialki,
                    prad = EXCLUDED.prad,
                    woda = EXCLUDED.woda,
                    kanalizacja = EXCLUDED.kanalizacja,
                    gaz = EXCLUDED.gaz,
                    zalesiona = EXCLUDED.zalesiona,
                    linia_wn = EXCLUDED.linia_wn,
                    inne_haczyki = EXCLUDED.inne_haczyki,
                    wady_opis = EXCLUDED.wady_opis,
                    podsumowanie = EXCLUDED.podsumowanie,
                    nr_dzialki = EXCLUDED.nr_dzialki,
                    obreb = EXCLUDED.obreb;
            """, (
                offer_id,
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

        # 3 sekundy odstępu (Groq ma limit 30 req/min, Gemini 10-15 req/min)
        if idx < len(rows):
            time.sleep(3.0)

    print(f"Zakończono analizę AI. Przeanalizowano poprawnie: {ok_count}/{len(rows)}.")
    cur.close()
    conn.close()


if __name__ == "__main__":
    main()