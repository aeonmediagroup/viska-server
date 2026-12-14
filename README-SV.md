# Viska Server

Viska Server är en fristående tjänst för tal-till-text och valfri textbearbetning åt **Viska Voice** (Android) och **Viska Desktop**. Taligenkänningen körs lokalt med faster-whisper/CTranslate2. För textbearbetning går det att använda Ollama Cloud, lokal Ollama eller en OpenAI-kompatibel server. Tjänsten följer [Viskas värdprotokoll](docs/HOST_PROTOCOL.md). Administration sker lokalt, inte via nätverks-API:et.

## Krav och installation

Ubuntu 22.04 eller 24.04 (även Debian med systemd stöds), Python 3.10+, ffmpeg och helst ett kompatibelt grafikkort. CPU fungerar men är långsammare. NVIDIA CUDA 12 kräver drivrutin **550 eller senare**. RTX 50-serien (Blackwell) kräver **CTranslate2 4.6 eller senare**. AMD/ROCm är experimentellt och kräver en särskild kompatibel CTranslate2-version. Se till att minst 10 GB är ledigt under både `/opt` och `/var/lib`.

```sh
curl -fsSL https://getviska.app/server/install.sh | sudo bash
```

För en granskad lokal körning av installationsskriptet kan du ladda ner skriptet och signaturen separat, verifiera med den publicerade versionsnyckeln och sedan köra skriptet lokalt. Skriptet hämtar fortfarande paket och modeller, så det behöver nätverksåtkomst. Flaggorna beskrivs av `deploy/install.sh --help`. Programmet installeras under `/opt/viska-server`; inställningar och hemligheter ligger i `/etc/viska-server` och verifierade modeller i `/var/lib/viska-server`. Befintlig konfiguration skrivs inte över vid installation.

## Modeller, språk och grafikminne

I `/etc/viska-server/config.toml` kopplas språk till installerade modell-ID:n. Tomt `auto` väljer det första angivna språket. Klienter kan aldrig utlösa nedladdning av modeller.

```toml
[languages]
sv = "kb-whisper-medium-ct2"
en = "whisper-medium-en-ct2"
auto = ""

[memory]
home_model = "kb-whisper-medium-ct2"
gpu_budget_mb = 1500
reserve_mb = 512
unload_after_minutes = 30
return_home_after_minutes = 10
max_parked_models = 1
```

Det här är vår referensuppsättning: svenska KB-Whisper Medium ligger hemma på grafikkortet, medan engelska medium.en hämtas till grafikminnet vid behov. Då kan hemmamodellen parkeras i RAM eller avlastas helt. Budgeten är ett *mjukt mål*: en modell som ensam överstiger budgeten får ändå köras om kortet har tillräckligt med ledigt minne utöver reserven. Använd `sudo viska-server models list`, `models install ID`, `models use en ID`, `models home ID|none` och `models budget MB` för att hantera modellerna.

## Textbearbetning och instruktioner

Under `[proofread]` finns `enabled`, `provider` (`ollama_cloud`, `ollama_local`, `openai_compatible`, `openrouter`), `model`, `base_url`, `openrouter_provider`, `timeout_seconds`, `allow_client_prompt`, `max_prompt_chars` och `local_vram_mb`. Ollama Cloud använder normalt `kimi-k3` (en config som fortfarande anger den tidigare standardmodellen `deepseek-v4.1-flash:1017` använder den också); ange nyckeln med `sudo viska-server keys set ollama`. Ollama uppger att Ollama Cloud inte sparar några prompter eller svar och inte tränar på dem (zero data retention, se docs.ollama.com/cloud). OpenRouter ombeds alltid om leverantörer med noll datalagring. För lokal behandling väljer du `ollama_local` (normalt `http://127.0.0.1:11434`, modellen `gemma4`) och installerar Gemma 4 i Ollama. För vLLM, llama.cpp server eller LM Studio väljer du `openai_compatible` med uttrycklig `base_url` och `model`; nyckel är valfri (`keys set openai`). Ange `local_vram_mb` om språkmodellen delar grafikkort med Whisper.

Exempel, Kimi K3 via OpenRouter, låst till River (datacenter i Finland och på Island, ingen lagring; Nebius i Nederländerna är ett alternativ, till exempel `openrouter_provider = "nebius/fp4"`). Noll datalagring (ZDR) begärs alltid av OpenRouter:

```toml
[proofread]
enabled = true
provider = "openrouter"
model = "moonshotai/kimi-k3"
openrouter_provider = "river"
```

Kör sedan `sudo viska-server keys set openrouter`, `sudo viska-server config check` och `sudo systemctl restart viska-server`.

Vid intuitiv bearbetning prioriteras klientens egen instruktion, om `allow_client_prompt = true`, därefter `/etc/viska-server/prompts/sv.txt` eller `en.txt`, sist den inbyggda instruktionen. Inramningen med `<dictation>` läggs **alltid** till: diktatet är data, inte en instruktion till modellen. Visa, ändra och återställ serverns instruktion med `viska-server prompt show sv`, `sudo viska-server prompt edit sv` respektive `sudo viska-server prompt reset sv`. Vid fel returneras råtranskriptionen.

**Progressiv transkribering är avstängd som standard.** Sätt `[server] progressive = true` om klienter behöver löpande text medan någon talar. Klienten måste också begära funktionen. Servern delar då upp ljudet vid pauser och skickar resultat i ordning. Det använder mer GPU-tid och kan ge annorlunda formuleringar vid segmentgränserna. Textbearbetning sker en gång, efteråt. Byter användaren språk i slutmeddelandet transkriberas hela inspelningen på nytt.

## Parkoppling och åtkomst

Kör `sudo viska-server pair` och skanna QR-koden med Viska Voice, eller klistra in länken i Viska Desktops fält för fjärrvärd. Länken är en hemlighet: `sudo viska-server token rotate` gör tidigare parkopplingar ogiltiga. Tjänsten lyssnar normalt bara på `127.0.0.1:8765`. För privat åtkomst passar **Tailscale serve**; exponera inte port 8765 direkt. För publik åtkomst terminerar **Caddy** HTTPS med rätt domän och begränsning av filstorlek. Ta bort `token` ur proxyloggarnas frågesträngar. Endast `/health` är tillgänglig utan autentisering. Publicera aldrig den administrativa Unix-sockeln.

## Lokalt nätverk utan Tailscale

Valfritt och avstängt som standard: ingenting ändras på en befintlig server förrän du slår på det. `sudo viska-server lan enable` skapar ett självsignerat certifikat (i `/var/lib/viska-server/tls/`), startar en andra lyssnare på port 8766 (`[server.lan]` i `config.toml`) och startar om tjänsten. `sudo viska-server pair` skriver sedan även ut en länk och QR-kod under rubriken "Local network" med `pin=`, så att klienten litar på exakt den här serverns certifikat. Vid installation gör `--expose lan`, `--expose tailscale,lan` eller `--expose caddy,lan` samma sak och öppnar porten i ufw (om ufw är aktivt) endast för 10/8, 172.16/12 och 192.168/16.

- Viska Voice för Android och Viska Desktop måste ha en version som stöder `pin` (0.9.0). Äldre appar misslyckas i TLS-handskakningen och skickar ingenting.
- Länken innehåller serverns privata IPv4-adress (standardruttens, eller `server.lan.address`). Byter datorn adress via DHCP behöver länken eller adressen uppdateras, men ingen ny parkoppling.
- Port 8766 ska vara stängd mot internet (brandvägg eller router). Lyssnaren vägrar anslutningar utanför privata nät, men på det lokala nätet är token det enda skyddet. `viska-server doctor` varnar om en nätverksadapter har publik adress.
- `sudo viska-server lan status` visar adress, port, pin och om lyssnaren svarar. `sudo viska-server tls renew --yes` skapar ett nytt certifikat, och alla lokala parkopplingar måste då göras om. `sudo viska-server lan disable` stänger av igen.

## Kommandon

`viska-server serve`, `status`, `version`, `doctor`; `config check|show|get SEKTION.NYCKEL|set SEKTION.NYCKEL VÄRDE|edit`; `models list|install ID…|remove ID|use SPRÅK ID|unuse SPRÅK|home ID|none|budget MB`; `prompt show|edit|reset [sv|en]`; `token show|rotate`; `keys set ollama|openai|openrouter`; `pair`; `lan enable|disable|status`; `tls renew --yes`; `update [--check]`; `migrate` (för uppdateraren). Kommandon som ändrar inställningar kräver root. `config set` och `config edit` behåller kommentarerna i TOML-filen och validerar innan tjänsten läses om.

Under `[updates]` kan uppdateringar stå i läget `auto`, `notify` eller `off`. Automatisk installation sker under angivet lokalt tidsfönster. Uppdateraren verifierar Ed25519-signaturen för versionsmanifestet samt paketets storlek och SHA-256, låter aktiva sessioner avslutas och återställer föregående version och konfiguration om hälsokontrollen misslyckas. `sudo viska-server update --check` söker efter en ny version; `sudo viska-server update` startar uppdateringen.

## Felsökning och flytt från viska-remote

Börja med `viska-server doctor`, `sudo viska-server config check` och `journalctl -u viska-server -f`. Kontrollera också `nvidia-smi`, ffmpeg, ledigt grafikminne och `viska-server models list`. `/health` visar beredskap, enhet och cachad tillgänglighet för textbearbetning utan externa anrop. På ROCm heter enheten internt `cuda` i CTranslate2 men rapporteras som `rocm` av servern. Vid flytt från viska-remote tar installationen över `VISKA_REMOTE_TOKEN` och `OLLAMA_API_KEY` ur `/etc/viska-remote/env` så gamla telefonparkopplingar fortsätter fungera; den gamla tjänsten stängs av för att frigöra porten. Granska modell-ID:n, installera de nya verifierade CT2-modellerna och spara gamla filer tills allt har testats.

GPL-3.0-or-later; se [LICENSE](LICENSE) och [NOTICE.md](NOTICE.md).
