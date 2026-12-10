"""Encontra contatos comerciais explicitamente publicados em páginas públicas."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; MapeadorResearch/1.0)"}
MAX_PAGES = 4
CNPJ_RE = re.compile(r"(?<!\d)(\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2})(?!\d)")
PHONE_RE = re.compile(r"(?:\+?55\s*)?(?:\(?\d{2}\)?\s*)?(?:9\s*)?\d{4}[-.\s]?\d{4}")
ROLE_RE = re.compile(
    r"(?i)\b(propriet[aá]ri[oa]|fundador[a]?|s[oó]ci[oa](?:-fundador[a]?)?|"
    r"gerente de compras|respons[aá]vel por compras|comprador[a]?|"
    r"respons[aá]vel por suprimentos|gerente|diretor[a]?)\b"
)
NAME_RE = re.compile(r"(?i)\b(?:propriet[aá]ri[oa]|fundador[a]?|s[oó]ci[oa]|comprador[a]?|gerente)\s*[:\-–]\s*([A-ZÀ-Ú][\wÀ-ÿ'’-]+(?:\s+[A-ZÀ-Ú][\wÀ-ÿ'’-]+){1,4})")


def _clean(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def find_public_business_contacts(lead: dict[str, Any], max_pages: int = MAX_PAGES) -> dict[str, Any]:
    """Inspeciona apenas páginas públicas da própria empresa; não infere nem adivinha contatos."""
    result: dict[str, Any] = {
        "contact_name": "",
        "contact_role": "",
        "contact_phone": "",
        "contact_whatsapp": "",
        "contact_source": "",
        "contact_confidence": "Não identificado",
        "contact_notes": [],
        "contact_sources": [],
        "contact_emails": [],
        "contact_phones": [],
        "contact_whatsapps": [],
        "cnpj": "",
        "cnpj_source": "",
    }
    base = str(lead.get("website") or "").strip()
    if not base.startswith(("https://", "http://")):
        # Preserve a publicly listed Maps business phone, but never label it as a person's direct number.
        maps_phone = _clean(str(lead.get("phone") or ""))
        if maps_phone:
            result["contact_phone"] = maps_phone
            result["contact_source"] = str(lead.get("link") or "")
            result["contact_confidence"] = "Telefone comercial listado no Google Maps"
        result["contact_notes"].append(
            "Site próprio não identificado. Nenhum contato direto de decisor foi atribuído; o telefone, se exibido, é apenas o contato comercial público do estabelecimento."
        )
        return result

    try:
        parsed_base = urlparse(base)
        root_host = parsed_base.netloc.lower().removeprefix("www.")
        first = requests.get(base, headers=HEADERS, timeout=5)
        first.raise_for_status()
        if "text/html" not in first.headers.get("content-type", "").lower():
            result["contact_notes"].append("O site não disponibilizou HTML público para consulta.")
            return result
    except requests.RequestException:
        result["contact_notes"].append("Não foi possível consultar o site público.")
        return result

    queue: list[str] = [first.url]
    visited: set[str] = set()
    phones: list[tuple[str, str]] = []
    whatsapps: list[tuple[str, str]] = []
    emails: list[tuple[str, str]] = []
    role_candidates: list[tuple[str, str, str]] = []

    while queue and len(visited) < max(1, min(max_pages, 8)):
        url = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        try:
            # Reutiliza a primeira resposta: não baixa a página inicial duas vezes.
            response = first if url == first.url else requests.get(url, headers=HEADERS, timeout=3)
            response.raise_for_status()
            if "text/html" not in response.headers.get("content-type", "").lower():
                continue
            soup = BeautifulSoup(response.text, "html.parser")
        except requests.RequestException:
            continue

        result["contact_sources"].append(response.url)
        text = _clean(soup.get_text(" ", strip=True))
        if not result["cnpj"]:
            cnpj_match = CNPJ_RE.search(text)
            if cnpj_match:
                digits = re.sub(r"\D", "", cnpj_match.group(1))
                if len(digits) == 14:
                    result["cnpj"] = digits
                    result["cnpj_source"] = response.url
        for match in NAME_RE.finditer(text):
            name = _clean(match.group(1))
            start = max(0, match.start() - 100)
            context = text[start:match.end() + 60]
            role_match = ROLE_RE.search(context)
            if role_match:
                role_candidates.append((name, _clean(role_match.group(1)), response.url))

        for match in re.finditer(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", text):
            email = match.group(0).strip(".,;:")
            emails.append((email, response.url))

        # Coleta links diretos de WhatsApp nos atributos HTML; não depende de IA.
        whatsapp_link_values: list[str] = []
        for tag in soup.find_all(True):
            attrs = getattr(tag, "attrs", {}) or {}
            # Só lê atributos que normalmente identificam o próprio botão/contato.
            for attr_name in ("href", "aria-label", "title", "data-tooltip"):
                attr_value = attrs.get(attr_name)
                values = attr_value if isinstance(attr_value, list) else [attr_value]
                for raw_value in values:
                    candidate = str(raw_value or "").strip()
                    if not candidate:
                        continue
                    if re.search(r"(?i)(wa\.me/|whatsapp\.com/(?:send|channel)|api\.whatsapp\.com|whatsapp://)", candidate):
                        whatsapp_link_values.append(urljoin(response.url, candidate))
                    elif attr_name != "href" and re.search(r"(?i)(?:whats?app|whats app|\bzap\b)", candidate):
                        labelled_number = re.search(
                            r"(?i)(?:\+?55\s*)?(?:\(?\d{2}\)?\s*)?(?:9\s*)?\d{4}[-.\s]?\d{4}",
                            candidate,
                        )
                        if labelled_number:
                            number = re.sub(r"\D", "", labelled_number.group(0))
                            if len(number) in (10, 11, 12, 13):
                                whatsapps.append((number, response.url))
        for whatsapp_link in whatsapp_link_values:
            match = re.search(r"(?i)(?:wa\.me/|phone=|to=)(\+?\d{8,15})", whatsapp_link)
            if match:
                digits = re.sub(r"\D", "", match.group(1))
                if len(digits) in (10, 11, 12, 13):
                    whatsapps.append((digits, response.url))

        for anchor in soup.find_all("a", href=True):
            href = _clean(anchor.get("href"))
            label = _clean(anchor.get_text(" ", strip=True))
            absolute = urljoin(response.url, href)
            low = absolute.lower()
            if low.startswith("mailto:"):
                email = absolute[7:].split("?")[0].strip()
                if "@" in email:
                    emails.append((email, response.url))
            if low.startswith("tel:"):
                number = re.sub(r"^tel:", "", absolute, flags=re.I).strip()
                if number:
                    if "whatsapp" in label.casefold() or "whats app" in label.casefold():
                        whatsapps.append((number, response.url))
                    else:
                        phones.append((number, response.url))
            if urlparse(absolute).netloc.lower().removeprefix("www.") == root_host:
                path = urlparse(absolute).path.lower()
                if any(word in (path + " " + label.lower()) for word in (
                    "contato", "contact", "equipe", "team", "sobre", "about", "empresa", "compras"
                )) and absolute.startswith(("https://", "http://")) and absolute not in visited and absolute not in queue:
                    queue.append(absolute)

        # Extract WhatsApp only when the public page explicitly labels the number as WhatsApp.
        for match in re.finditer(
            r"(?i)\b(?:whats?app|whats app|zap)\b(?:\s+(?:comercial|atendimento))?\s*[:\-–]?\s*((?:\+?55\s*)?(?:\(?\d{2}\)?\s*)?(?:9\s*)?\d{4}[-.\s]?\d{4})",
            text,
        ):
            number = _clean(match.group(1))
            digits = re.sub(r"\D", "", number)
            if len(digits) in (10, 11, 12, 13):
                whatsapps.append((number, response.url))

        # Other public numbers remain ordinary phones, never inferred to be WhatsApp.
        for match in PHONE_RE.finditer(text):
            number = _clean(match.group(0))
            digits = re.sub(r"\D", "", number)
            if len(digits) >= 10:
                phones.append((number, response.url))

    def unique(items: list[tuple[str, str]]) -> list[tuple[str, str]]:
        seen: set[str] = set()
        out: list[tuple[str, str]] = []
        for value, source in items:
            key = re.sub(r"\D", "", value)
            if key and key not in seen:
                seen.add(key)
                out.append((value, source))
        return out

    phones = unique(phones)
    whatsapps = unique(whatsapps)
    email_seen: set[str] = set()
    unique_emails: list[tuple[str, str]] = []
    for value, source in emails:
        key = value.casefold()
        if key not in email_seen:
            email_seen.add(key)
            unique_emails.append((value, source))
    emails = unique_emails
    result["contact_emails"] = [value for value, _ in emails]
    result["contact_phones"] = [value for value, _ in phones]
    result["contact_whatsapps"] = [value for value, _ in whatsapps]
    if role_candidates:
        result["contact_name"], result["contact_role"], source = role_candidates[0]
        result["contact_source"] = source
        result["contact_confidence"] = "Nome/cargo publicado"
    if whatsapps:
        result["contact_whatsapp"], source = whatsapps[0]
        result["contact_source"] = result["contact_source"] or source
        result["contact_confidence"] = "WhatsApp publicado explicitamente no site"
        result["contact_sources"].append(source)
    if phones:
        result["contact_phone"], source = phones[0]
        if not result["contact_source"]:
            result["contact_source"] = source
        if result["contact_confidence"] == "Não identificado":
            result["contact_confidence"] = "Telefone comercial publicado"
    if not result["contact_name"]:
        result["contact_notes"].append(
            "Nome e cargo do decisor não foram encontrados nas páginas examinadas. Os telefones encontrados são contatos publicados pela empresa e não foram atribuídos a uma pessoa."
        )
    if not result["contact_phone"] and not result["contact_whatsapp"]:
        result["contact_notes"].append("Nenhum telefone ou WhatsApp foi identificado nas páginas públicas examinadas.")
    result["contact_sources"] = list(dict.fromkeys(result["contact_sources"]))
    return result
