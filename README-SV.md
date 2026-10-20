# Viska Remote (server för Viska Voice)

## Vad det är

En liten tjänst som körs på GPU-datorn och håller
KB-Whisper Large (faster-whisper / CTranslate2) laddad i grafikminnet hela tiden.
Mobilen (GrapheneOS, appen Viska Voice) skickar ljud över Tailscale, får tillbaka
text på under en sekund och kan valfritt låta Ollama Cloud (`deepseek-v4.1-flash`)
göra "intuitiv korrekturläsning" med exakt samma prompter som Viska på skrivbordet.

- `GET  /health` – status, ingen token krävs (läcker ingen data)
- `WS   /v1/dictate` – dikteringsström, protokollet står i `../PROTOCOL.md`
- `POST /v1/audio/transcriptions` – OpenAI-kompatibel, för test med `curl`

Tjänsten lyssnar bara på `127.0.0.1:8765`. `tailscale serve` lägger HTTPS framför,
och bara enheter i ditt tailnet når den. Varje anrop (utom `/health`) kräver token.

## Installation på GPU-datorn

Förutsättningar: Ubuntu/Debian med systemd, NVIDIA-drivrutin (570 eller nyare
krävs för RTX 5090), Tailscale inloggat, Python 3.11-3.13, `ffmpeg` (bara för
`POST`-endpointen). HTTPS-certifikat måste vara aktiverade i Tailscale admin
(DNS, "HTTPS Certificates").

```bash
sudo apt install python3 python3-venv ffmpeg     # om något saknas
# kopiera mappen server/ till GPU-datorn, t.ex. med scp eller USB, och:
cd server
sudo ./deploy/install.sh
```

Skriptet är idempotent (kan köras om vid uppdatering) och gör följande:

1. skapar systemanvändaren `viska-remote` och `/var/lib/viska-remote`
2. skapar en venv i `/opt/viska-remote/venv` (använder `uv` om det finns) och
   installerar paketet, `nvidia-cublas-cu12` och `nvidia-cudnn-cu12` (cuBLAS/cuDNN 9)
3. skriver `/opt/viska-remote/bin/viska-remote-run`, som sätter `LD_LIBRARY_PATH`
   till venvens CUDA-bibliotek, på samma sätt som `/usr/bin/viska` gör
4. skapar `/etc/viska-remote/env` (rättigheter 0600) med en genererad token, och
   frågar efter `OLLAMA_API_KEY` (Enter hoppar över; utan nyckel är korrekturläsning av)
5. installerar och startar `viska-remote.service`
6. kör `tailscale serve --bg --https=443 http://127.0.0.1:8765`
7. skriver ut ts.net-adressen och token. Skriv in båda i appen.

Första starten hämtar KB-Whisper Large (cirka 3 GB, samma version som Viska)
till `/var/lib/viska-remote/models`. Följ med med `journalctl -u viska-remote -f`.
Så länge modellen laddas svarar `/health` med `"ready": false`.

RTX 5090 är Blackwell (sm_120) och kräver CTranslate2 4.6 eller nyare (byggd för
CUDA 12.8). Det är låst i `pyproject.toml`. Får du "no kernel image is available"
i loggen: kör `sudo /opt/viska-remote/venv/bin/pip install -U ctranslate2`.
Om nedladdningen från Hugging Face hänger sig, lägg `HF_HUB_DISABLE_XET=1` i env-filen.

### Inställningar

Allt ligger i `/etc/viska-remote/env` (se `deploy/env.example`). Efter ändring:
`sudo systemctl restart viska-remote`.

| Variabel | Standard |
|---|---|
| `VISKA_REMOTE_TOKEN` | krävs |
| `OLLAMA_API_KEY` | tom = ingen korrekturläsning |
| `MODEL` | `KBLab/kb-whisper-large` (får också vara en lokal katalog) |
| `DEVICE` | `auto` (cuda om ett kort finns) |
| `COMPUTE_TYPE` | `int8_float16` på cuda, `int8` på cpu |
| `PROOFREAD_MODEL` / `PROOFREAD_TIMEOUT` | `deepseek-v4.1-flash` / `4.0` s |

## Kontrollera att det fungerar

```bash
# 1. Tjänsten och modellen (ready ska bli true efter någon minut)
systemctl status viska-remote
curl https://<värd>.<tailnet>.ts.net/health
#  {"status":"ok","model":"kb-whisper-large","device":"cuda","compute_type":"int8_float16","ready":true,"proofread":true,...}

# 2. Modellen ligger i grafikminnet (ca 2-3 GB för processen python)
nvidia-smi

# 3. Latens, med en svensk WAV-fil, från valfri enhet i tailnetet
cd server && python -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python scripts/latency_test.py prov.wav \
    --url https://<värd>.<tailnet>.ts.net --token <TOKEN> --proofread
#  --no-pace skickar ljudet direkt i stället för i realtid; --repeat 5 upprepar

# 4. Transkribera en fil med curl
curl -H "Authorization: Bearer <TOKEN>" -F file=@prov.wav -F language=sv \
     -F proofread=intuitive https://<värd>.<tailnet>.ts.net/v1/audio/transcriptions
```

`latency_test.py` skriver ut tiden från `end` till `result`, som är det du märker
som väntetid efter att du släppt knappen, samt RTT mot `/health`.

Tester (kräver inte GPU): `pip install -e '.[dev]' && pytest`.

## Säkerhet

- Tjänsten binder bara `127.0.0.1`. Öppna aldrig porten 8765 i brandväggen och
  använd inte `tailscale funnel` (det skulle göra den publik på internet).
- Token är en lång slumpsträng och jämförs i konstant tid. Behandla den som ett lösenord.
  Byt token genom att ändra raden i `/etc/viska-remote/env` och starta om tjänsten.
- Föredra headern `Authorization` (det gör appen). Fallbacken `?token=` finns, och
  tjänsten maskerar den i sina loggar, men URL:er kan hamna i andra loggar på vägen.
- Ljud och text loggas aldrig, bara längd, bytes och tider. Ljudet hålls i minnet
  och skrivs inte till disk (`POST` avkodas via en pipe till ffmpeg).
- Korrekturläsning skickar den transkriberade texten (inte ljudet) till Ollama Cloud.
  Utan `OLLAMA_API_KEY` lämnar ingenting datorn.
- Tjänsten körs som en oprivilegierad användare med `ProtectSystem=strict`.

### Förslag på Tailscale ACL

Låt bara mobilen nå GPU-datorn på 443. Exempel för tailnet-policyn
(admin console, Access controls). Ersätt namnen med dina egna:

```jsonc
{
  "tagOwners": { "tag:gpu": ["autogroup:admin"], "tag:phone": ["autogroup:admin"] },
  "acls": [
    // telefonen får bara prata HTTPS med GPU-datorn
    { "action": "accept", "src": ["tag:phone"], "dst": ["tag:gpu:443"] }
    // ... dina övriga regler
  ]
}
```

Tagga datorn med `sudo tailscale up --advertise-tags=tag:gpu` och telefonen som `tag:phone`.
Har du redan en "allt till alla"-regel behöver den bytas mot mer specifika regler
för att ACL:en ska ha effekt.

## Felsökning

| Symptom | Åtgärd |
|---|---|
| `ready` förblir `false` | `journalctl -u viska-remote -n 100`: nedladdning pågår, eller CUDA-fel |
| `libcudnn`/`libcublas` saknas | kör `install.sh` igen; kontrollera `nvidia/cudnn/lib` i venv |
| `no kernel image is available` | uppdatera CTranslate2 (se ovan), drivrutin >= 570 |
| `status: "error"` i `/health` | modellen kunde inte laddas, se loggen |
| 401 | fel token |
| `proofread_timeout` i svaret | Ollama Cloud svarade inte inom 4 s; råtexten används |

## Samverkan med Viska-appen (ingen dubbel modell på disk)
Om Viska-appen redan har laddat ned **KB-Whisper Large CT2** läser viska-remote samma filer i
`~/.local/share/viska/models/kb-whisper-large-ct2` (eller `models_dir` från Viskas config.json).
`install.sh` gör det automatiskt. Har tjänsten redan installerats kör du:

    sudo ./server/deploy/use-viska-model.sh

Skriptet kör tjänsten som din användare (med hemkatalogen skrivskyddad), sätter `MODEL=` i
`/etc/viska-remote/env`, tar bort en eventuell dubbelkopia i `/var/lib/viska-remote` och startar om.

Grafikminnet delas däremot inte: två processer kan inte dela en CTranslate2-modell i VRAM. Viska-appen
och viska-remote har var sin kopia, ungefär 2–3 GB var med int8_float16.
