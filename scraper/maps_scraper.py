"""Coleta experimental de informações comerciais públicas do Google Maps.

Os seletores podem mudar. Não contorna CAPTCHA, login, bloqueios ou controles
de acesso. Para uso comercial contínuo, avalie a Google Maps Platform Places API
e respeite os termos aplicáveis.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote_plus

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)


def _clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


async def _goto_with_retries(page, url: str, timeout: int = 18000) -> bool:
    """Tenta recuperar falhas transitórias de rede sem derrubar a automação."""
    import asyncio
    for attempt, delay in enumerate((0, 1), start=1):
        if delay:
            await asyncio.sleep(delay)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return True
        except Exception as exc:
            message = str(exc)
            transient = any(token in message for token in (
                "ERR_NETWORK_CHANGED", "ERR_INTERNET_DISCONNECTED",
                "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED",
                "ERR_NAME_NOT_RESOLVED", "Timeout"
            ))
            if not transient or attempt == 2:
                logger.warning("Navegação falhou após %s tentativa(s): %s | %s", attempt, url, message[:220])
                return False
            logger.warning("Falha de rede na tentativa %s/2; aguardando para tentar novamente: %s", attempt, message[:160])
    return False


async def search_google_maps(term: str, limit: int = 10, exclude_links: set[str] | None = None) -> list[dict[str, str]]:
    """Retorna leads com nome, categoria, link, telefone, endereço e site quando disponíveis."""
    term = _clean(term)
    if not term:
        raise ValueError("O termo de pesquisa não pode estar vazio.")
    if limit < 1:
        raise ValueError("O limite deve ser maior que zero.")

    results: list[dict[str, str]] = []
    excluded = {str(link).split("?")[0].rstrip("/") for link in (exclude_links or set()) if link}
    # Read extra cards so duplicates in the local history do not consume the requested result count.
    scan_limit = min(45, max(limit * 2, limit + 10))
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(locale="pt-BR", viewport={"width": 1365, "height": 900})
        page = await context.new_page()
        try:
            search_url = f"https://www.google.com/maps/search/{quote_plus(term)}"
            if not await _goto_with_retries(page, search_url, timeout=10000):
                return []
            feed = page.locator('div[role="feed"]')
            try:
                await feed.wait_for(timeout=6000)
            except PlaywrightTimeoutError:
                logger.warning("Lista indisponível; o Maps pode ter mudado ou limitado o acesso.")
                return []

            previous = -1
            stagnant_rounds = 0
            for _ in range(min(24, max(8, scan_limit // 3))):
                count = await feed.locator('div[role="article"]').count()
                if count >= scan_limit:
                    break
                if count == previous:
                    stagnant_rounds += 1
                    if stagnant_rounds >= 3:
                        break
                else:
                    stagnant_rounds = 0
                previous = count
                await feed.evaluate("(el) => el.scrollBy(0, el.clientHeight)")
                await page.wait_for_timeout(300)

            cards = await feed.locator('div[role="article"]').all()
            candidates: list[dict[str, str]] = []
            seen: set[str] = set()
            for card in cards:
                if len(candidates) >= scan_limit:
                    break
                try:
                    anchor = card.locator('a[href*="/maps/place/"]').first
                    link = _clean(await anchor.get_attribute("href", timeout=1500))
                    name = _clean(await anchor.get_attribute("aria-label", timeout=1500))
                    lines = [_clean(x) for x in (await card.inner_text(timeout=1500)).splitlines() if _clean(x)]
                    if not name and lines:
                        name = lines[0]
                    if not name or not link:
                        continue
                    if link.startswith("/"):
                        link = "https://www.google.com" + link
                    normalized_link = link.split("?")[0].rstrip("/")
                    if normalized_link in seen or normalized_link in excluded:
                        continue
                    seen.add(normalized_link)
                    category = ""
                    for line in lines[1:]:
                        low = line.lower()
                        if len(line) <= 90 and not any(token in low for token in (
                            "★", "estrelas", "avaliaç", "aberto", "fechado", " km", "min",
                            " r$", "·", "visualizações"
                        )):
                            category = line
                            break
                    candidates.append({
                        "name": name, "category": category or "Não identificada",
                        "link": link, "phone": "", "address": "", "website": "",
                    })
                except Exception as exc:
                    logger.debug("Cartão ignorado: %s", exc)

            # Visit detail pages only for genuinely new establishments, keeping search faster.
            async def read_public_field(selectors: list[str], prefixes: tuple[str, ...]) -> str:
                """Try several stable attributes and visible text for a Maps detail field."""
                for selector in selectors:
                    locator = page.locator(selector).first
                    try:
                        if not await locator.count():
                            continue
                        for attribute in ("aria-label", "data-tooltip", "title"):
                            value = _clean(await locator.get_attribute(attribute, timeout=1000))
                            if value:
                                value = re.sub(
                                    r"^(?:" + "|".join(re.escape(p) for p in prefixes) + r")\s*:?[\s]*",
                                    "", value, flags=re.IGNORECASE
                                ).strip()
                                if value and value.casefold() not in {"telefone", "phone", "endereço", "address"}:
                                    return value
                        value = _clean(await locator.inner_text(timeout=1000))
                        if value:
                            value = re.sub(
                                r"^(?:" + "|".join(re.escape(p) for p in prefixes) + r")\s*:?[\s]*",
                                "", value, flags=re.IGNORECASE
                            ).strip()
                            if value and value.casefold() not in {"telefone", "phone", "endereço", "address"}:
                                return value
                    except Exception:
                        continue
                return ""

            # Open a small number of detail pages to keep each search cycle bounded.
            detail_limit = min(limit, len(candidates))
            for lead in candidates[:detail_limit]:
                try:
                    if not await _goto_with_retries(page, lead["link"], timeout=6500):
                        results.append(lead)
                        continue
                    try:
                        await page.locator("h1").first.wait_for(timeout=1500)
                    except PlaywrightTimeoutError:
                        logger.debug("Título do estabelecimento não carregou: %s", lead["name"])
                    # Maps has changed the DOM over time; use several selector and text fallbacks.
                    lead["phone"] = await read_public_field(
                        [
                            'button[data-item-id^="phone:tel:"]',
                            '[data-item-id^="phone:tel:"]',
                            'button[aria-label*="Telefone"]',
                            'button[aria-label*="Phone"]',
                            '[data-tooltip*="Telefone"]',
                            '[data-tooltip*="Phone"]',
                        ],
                        ("Telefone", "Phone", "Ligar", "Call"),
                    )
                    lead["address"] = await read_public_field(
                        [
                            'button[data-item-id="address"]',
                            '[data-item-id="address"]',
                            'button[aria-label*="Endereço"]',
                            'button[aria-label*="Address"]',
                            '[data-tooltip*="Endereço"]',
                            '[data-tooltip*="Address"]',
                        ],
                        ("Endereço", "Address", "Copiar endereço", "Copy address"),
                    )
                    website_link = page.locator('a[data-item-id="authority"]').first
                    if await website_link.count():
                        lead["website"] = _clean(await website_link.get_attribute("href"))
                    # Se a ficha do Maps expuser um link direto de WhatsApp, captura o número publicado.
                    whatsapp_links = page.locator(
                        'a[href*="wa.me/"], a[href*="whatsapp.com/send"], '
                        'a[href*="api.whatsapp.com"], a[href^="whatsapp://"]'
                    )
                    for whatsapp_index in range(min(await whatsapp_links.count(), 6)):
                        whatsapp_href = _clean(await whatsapp_links.nth(whatsapp_index).get_attribute("href", timeout=1000))
                        whatsapp_match = re.search(r"(?:wa\.me/|phone=|to=)(\+?\d{8,15})", whatsapp_href, re.I)
                        if whatsapp_match:
                            lead["whatsapp"] = whatsapp_match.group(1)
                            lead["whatsapp_source"] = lead["link"]
                            break
                    menu_link = page.locator(
                        'a[data-item-id*="menu"], a[aria-label*="Cardápio"], a[aria-label*="Menu"]'
                    ).first
                    if await menu_link.count():
                        lead["menu_url"] = _clean(await menu_link.get_attribute("href"))
                except Exception as exc:
                    logger.debug("Detalhes incompletos para %s: %s", lead["name"], exc)
                results.append(lead)
            # Mantém os cartões restantes mesmo quando não abrimos suas fichas detalhadas.
            # Assim uma ficha lenta não elimina resultados já coletados da pesquisa.
            results.extend(candidates[detail_limit:limit])
        finally:
            await context.close()
            await browser.close()
    return results[:limit]


async def fetch_place_address(place_url: str) -> str:
    """Abre a ficha exata de um local no Google Maps e tenta ler seu endereço público."""
    place_url = _clean(place_url)
    if not place_url.startswith("https://www.google.com/maps/"):
        return ""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(locale="pt-BR", viewport={"width": 1365, "height": 900})
        page = await context.new_page()
        try:
            await page.goto(place_url, wait_until="domcontentloaded", timeout=18000)
            selectors = [
                'button[data-item-id="address"]',
                '[data-item-id="address"]',
                'button[aria-label*="Endereço"]',
                'button[aria-label*="Address"]',
                '[data-tooltip*="Endereço"]',
                '[data-tooltip*="Address"]',
            ]
            for selector in selectors:
                locator = page.locator(selector).first
                try:
                    if not await locator.count():
                        continue
                    value = _clean(await locator.get_attribute("aria-label", timeout=1800))
                    if not value:
                        value = _clean(await locator.get_attribute("data-tooltip", timeout=1800))
                    if not value:
                        value = _clean(await locator.inner_text(timeout=1800))
                    value = re.sub(r"^(?:Endereço|Address|Copiar endereço|Copy address)\s*:?[\s]*", "", value, flags=re.IGNORECASE).strip()
                    if value and value.casefold() not in {"endereço", "address", "copiar endereço", "copy address"}:
                        return value
                except Exception:
                    continue
            return ""
        finally:
            await context.close()
            await browser.close()
