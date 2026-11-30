# Backtest obchodního bota

Simulace na historických datech z Yahoo Finance. Viz omezení na konci.

## config-aggressive.yaml

### Aktivní strategie US (68% účtu)
Období: 2025-03-21 – 2026-11-27
- Výsledek: **-77.7%** (z 3400 na 759 €)
- Největší propad: -81.6%
- Uzavřené obchody: 264, úspěšnost 32%
- Průměrný zisk / ztráta: +99.5 € / -61.3 €
- Otevřené na konci: 3
- Podle typu: spike 130× (-1859 €), breakout 134× (-825 €)
- Nejlepší: RGTI +567 €, ARM +529 €, HIMS +431 €
- Nejhorší: IONQ -235 €, RGTI -192 €, APP -180 €
- Srovnání: S&P 500 (SPY) za stejné období +23.7%

### Aktivní strategie EU (68% účtu)
Období: 2025-03-20 – 2026-11-27
- Výsledek: **-62.7%** (z 3400 na 1270 €)
- Největší propad: -63.5%
- Uzavřené obchody: 210, úspěšnost 36%
- Průměrný zisk / ztráta: +57.4 € / -47.7 €
- Otevřené na konci: 3
- Podle typu: spike 84× (-1308 €), breakout 126× (-830 €)
- Nejlepší: DHER.DE +355 €, R3NK.DE +273 €, ENR.DE +233 €
- Nejhorší: R3NK.DE -153 €, UBI.PA -139 €, UBI.PA -138 €
- Srovnání: DAX (EXS1.DE) za stejné období +26.4%

### Poklesová strategie (30% účtu, posledních ~60 dní)
Období: 2026-09-03 – 2026-11-27
- Výsledek: **-12.5%** (z 1500 na 1313 €)
- Největší propad: -20.5%
- Uzavřené obchody: 15, úspěšnost 100%
- Průměrný zisk / ztráta: +6.2 € / +0.0 €
- Otevřené na konci: 4
  - ADBE: nákup 287.55, teď 234.94 (-68.4 €)
  - NFLX: nákup 81.22, teď 60.98 (-93.1 €)
  - ORCL: nákup 155.57, teď 106.51 (-117.8 €)
  - TSLA: nákup 397.54, teď 400.36 (+2.6 €)
- Podle typu: dip 15× (+92 €)
- Nejlepší: AIR.PA +7 €, MC.PA +7 €, SIE.DE +7 €
- Nejhorší: LLY +6 €, AMD +6 €, AMD +6 €
- Srovnání: S&P 500 (SPY) za stejné období -5.6%

## config.yaml

### Aktivní strategie US (70% účtu)
Období: 2025-03-21 – 2026-11-27
- Výsledek: **+20.5%** (z 3500 na 4216 €)
- Největší propad: -29.7%
- Uzavřené obchody: 159, úspěšnost 42%
- Průměrný zisk / ztráta: +99.8 € / -64.9 €
- Otevřené na konci: 1
- Podle typu: breakout 159× (+710 €)
- Nejlepší: ARM +466 €, MRVL +413 €, ABNB +310 €
- Nejhorší: DDOG -225 €, RBLX -163 €, MU -159 €
- Srovnání: S&P 500 (SPY) za stejné období +23.7%

### Aktivní strategie EU (70% účtu)
Období: 2025-03-20 – 2026-11-27
- Výsledek: **+12.6%** (z 3500 na 3939 €)
- Největší propad: -26.0%
- Uzavřené obchody: 143, úspěšnost 41%
- Průměrný zisk / ztráta: +70.7 € / -43.1 €
- Otevřené na konci: 1
- Podle typu: breakout 143× (+434 €)
- Nejlepší: STMPA.PA +315 €, IFX.DE +215 €, HAG.DE +212 €
- Nejhorší: STMPA.PA -161 €, ZAL.DE -129 €, ASML.AS -101 €
- Srovnání: DAX (EXS1.DE) za stejné období +26.4%

## Omezení simulace

- Aktivní strategie: denní data, vstup za cenu spouštěče během dne, stop za cenu stopu (při mezeře za otevírací cenu). Skutečné plnění může být horší.
- Poklesová strategie: 5minutová data jen za ~60 dní (víc Yahoo nedává).
- Náklady na stranu: 0,20 % u USD akcií, 0,05 % u EUR akcií.
- Minulost nezaručuje budoucnost; seznam akcií je vybraný dnes (zkreslení přeživších).
