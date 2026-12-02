# vinted-notifier

Controlla le ricerche Vinted elencate in `config.json` ogni 20 minuti circa (GitHub Actions) e invia su Telegram ogni articolo nuovo.

- Ricerche: modifica `config.json` e aggiungi `{ "name": "...", "url": "URL della ricerca Vinted" }` dentro `searches`.
- Token del bot: Secret `TELEGRAM_BOT_TOKEN` (Settings → Secrets and variables → Actions).
- Avvio manuale: scheda Actions → Vinted Notifier → Run workflow.

## Cacciatore di affari

Aggiungi `margine_min` a una ricerca e diventa una ricerca "affari": ricevi la notifica solo se l'articolo costa abbastanza meno di quanto vale.

```json
{
  "name": "Jordan 1 affari",
  "url": "https://www.vinted.it/catalog?search_text=jordan%201%20mid&price_to=80&currency=EUR",
  "margine_min": 40,
  "taglie": ["42", "43"],
  "escludi": ["bambino"]
}
```

- `margine_min`: guadagno minimo in euro (valore stimato meno prezzo totale con protezione acquisti).
- `valore` (facoltativo): quanto rivendi l'articolo, se lo sai già. Senza, lo script lo stima da solo: prezzo mediano degli annunci Vinted della stessa ricerca senza limite di prezzo (ricalcolato ogni 6 ore).
- `taglie` (facoltativo): solo queste taglie.
- `escludi` (facoltativo): parole che fanno scartare l'annuncio. Già scartati sempre: replica, fake, falso, imitazione, inspired, 1:1, "tipo …", "stile …" e simili.
- Se il prezzo è sotto il 20% del valore, la notifica avvisa di controllare che sia originale.

Prova senza mandare messaggi: `python vinted_notifier.py --once --dry-run`.
