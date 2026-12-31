# factory-policy

AI-native yazılım fabrikasının kuralları ve kendine ait kodu. Tasarım: `tezgah-ai/factory-knowledge`, `docs/designs/ai-native-factory.md`.

## Bu repoda ne durur

| Yol | İçerik |
| :-- | :-- |
| `defaults/rules.yaml` | Kuralların modları (`off / observe / enforce`) |
| `defaults/path-ownership.yaml` | Path class'ları: hangi yola hangi rol yazar |
| `defaults/limits.yaml` | Budget cap, tur sınırları, timeout'lar |
| `defaults/identity.yaml` | Kimlik modu (`bootstrap` ya da `apps`) ve status adları |
| `defaults/tools/` | Test aracı başına kural verisi |
| `roles/agents.yaml` | Agent rolleri: path class, gateway işlevleri, request type'lar, görünürlük |
| `roles/humans.yaml`, `approvals/policy.yaml` | İnsan rolleri ve onay kuralları |
| `roles/<rol>/prompt.md` | Rol prompt'ları; `roles/_protocol.md` workspace protokolü |
| `projects.yaml` | Fabrikanın yönettiği projeler ve repoları |
| `contracts/` | Schema'lar (`factory.yaml`, `intent.yaml`, `trace.yaml`, roller, verdict) |
| `templates/` | Proje repolarına verilen şablonlar |
| `checks/` | `gate-policy`, `intent-lint`, `tests-red`, `acceptance-coverage`, `factory.yaml` validation'ı, CI çalıştırıcısı |
| `orchestrator/` | Work item state machine'i, session runner, session gateway |
| `.github/actions/` | Proje repolarının çağırdığı action'lar: `ci`, `gate-policy`, `deploy`; holdout reposunun çağırdığı `holdout` |
| `tools/` | Kurulum yardımcıları: `setup_repo.py` (label, ruleset, güvenlik taramaları), `pin_policy.py` (projedeki action'ları bir SHA'ya pin'ler) |
| `drills/` | Elle koşulan drill'ler: `gateway_precheck.py` (sahte agent), `agent_drill.py` (gerçek agent'ın çıktısına bilinen bir kusur ekler: teste özel kod, güvenlik açığı, zayıf test), `v9.py` (referans intent'i sıfırlanmış fixture repoda üst üste koşar; veri `v9-reference.yaml`), `faz1_negative.py` (Faz 1 kurallarının ihlallerini canlıda reddettirir; agent çalışmaz), `faz2_observe.py` (altı PR ile observe kurallarını canlıda gösterir; agent çalışmaz) |

Değerler veridir: bir eşiği, bir modu ya da bir izni değiştirmek kod değişikliği istemez.

## Akış

```
issue (intent) → intent agent → spec PR → intent-lint → nokta 1 onayı → merge
  → test writer → tests-red (valid red) → coder → ci → verifier + code reviewer
  → gate-policy → merge → test deploy'u → archive PR → bitti
```

State'ler: `intent → spec → tests_red → build → verify → merged_test → deployed_test`; ayrıca `parked` ve `cancelled`. Döngü sınırı aşılınca, budget cap dolunca ya da bir agent insana soru sorunca iş park edilir; issue'ya `resume` label'ı eklenince kaldığı yerden devam eder.

## Çalıştırma (yerel profil)

Gerekenler: Python 3.12, Node 22, git, `gh auth login` ile oturum açılmış GitHub CLI, oturum açılmış `claude` CLI.

Projenin `projects.yaml`'da `board`'u varsa GitHub CLI token'ında `project` scope'u da gerekir: `gh auth refresh -s project`. Board'da beklenen alan ve sütun adları `orchestrator/board.py`'dedir.

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e .[dev]     # Linux/macOS: .venv/bin/python
python -m pytest tests -q                 # kontrollerin unit test'leri
python -m orchestrator doctor             # kurulum kontrolü
python -m orchestrator run                # poll döngüsü; Ctrl+C ile durur
python -m orchestrator status             # açık işler: nerede, ne kadardır, neyi bekliyor
python -m orchestrator log '#444' -f      # bir işin okunur günlüğü; REF'siz bütün fabrika, --problems yalnızca sorunlar
python -m orchestrator health             # orchestrator yaşıyor mu, takılan iş, hata, yedek, disk (sorun varsa çıkış kodu 1)
python -m orchestrator trace '#444'       # karar zinciri: kim, neye dayanarak
python -m orchestrator revert '#444'      # geri alma planı; --open --reason "..." insan PR'larını açar
python -m orchestrator kill-switch on     # yeni session'ları ve merge'leri durdurur (çalışan session adımını bitirir); açık PR'ların gate-policy sonucu yenilenir
python -m orchestrator report             # M6 ölçümleri: iş başına süre, maliyet, müdahale, bulgu (audit log'dan, Markdown)
```

Kayıtlar `FACTORY_HOME` klasöründe durur (varsayılan `~/.factory`): `factory.db` (work item'lar), `audit.jsonl` (audit log), `sessions/` (her session'ın workspace'i ve çıktısı).

Agent'lar varsayılan olarak bu makinede oturum açılmış `claude` hesabıyla çalışır. Console API anahtarıyla çalıştırmak için `FACTORY_HOME/secrets.env` dosyasına `ANTHROPIC_API_KEY=...` satırı yazılır (dosya repoda durmaz); `doctor` hangisinin kullanıldığını gösterir.

Bir iş başlatmak için proje reposunda **Intent** issue'su açılır. Spec PR'ını onaylamak için PR'da *Review changes → Comment* ile `/approve`, düzeltme istemek için `/revise <istek>` yazılır.

## Geri alma

`revert` işin bütün merge'lerini audit log'dan bulur, ters sırayla geri almayı dener ve conflict'leri gösterir; `--open` olmadan hiçbir şey yazmaz. PR'lar insan PR'ıdır ve merge'i insan yapar. Sıra önce hub, sonra son merge olandan başlayarak servislerdir. Plan "üstüne iş binmiş" diyorsa davranış yeni bir intent'le düzeltilir. Sonuç işin karar zincirine yazılır.

## Holdout (observe)

Projenin `factory.yaml`'ında `holdout_repo` yazıyorsa ve `holdout` kuralı `off` değilse: spec merge olunca holdout writer, yalnızca spec'i görerek private holdout reposunun `wi/<WI>/holdout` branch'ine ek senaryolar yazar. CI yeşil olunca orchestrator o repodaki `holdout` workflow'unu ister; workflow projenin commit'ini kurar ve senaryoları çalıştırır. Sonuç proje PR'ına `factory/holdout` status'ü olarak yalnızca sayılarla yazılır (hangi senaryonun kaldığı audit log'dadır; agent'lara verilmez). Holdout hiçbir adımı tutmaz: session ya da koşu başarısız olursa `holdout.skipped` yazılır ve iş devam eder. Bütün testler aynı kurulum hatasıyla düşerse ürün sınanmamıştır: holdout writer testleri bir kez düzeltir (`holdout.repairs`), yine düşerse sonuç "ürün sınanmadı" diye yazılır. Örnek holdout reposu: `tezgah-ai/factory-drill-fixture-holdout`.

## Kimlik modu

`defaults/identity.yaml`, `mode`:

*   `bootstrap`: GitHub App'ler kurulmadan önceki düzen; geri alma yolu olarak durur. Bütün yazmalar operator hesabının token'ıyla yapılır; rol, commit'in `Factory-Role` trailer'ından okunur. Kimlik **doğrulanmaz**: görev ayrımı gateway'in ön kontrolüne ve workspace görünürlüğüne dayanır. `identity-verified` kuralı bunu her PR'da raporlar.
*   `apps` (şimdiki): her rol kendi GitHub App'iyle yazar ve `gate-policy` push eden App'e bakar. Gateway rolün installation token'ını `orchestrator/apptoken.py` ile üretir: `roles/agents.yaml`'da `app_id`, orchestrator host'unda `FACTORY_HOME/keys/<rol>.pem` (`pip install -e .[apps]`).

**Claude'un kimliği.** Yazarın adına çalışan Claude, `tezgah-claude` App'iyle yazar: `python tools/as_claude.py tezgah-ai/<repo> -- gh ...`. Onay yetkisi `roles/humans.yaml`'daki `delegates` satırıdır; `decides: false` onayı kapatır, satırın silinmesi bütün yetkiyi kaldırır. Audit log'da `human:` yerine `delegate:tezgah-claude[bot]` ve kimin adına çalıştığı yazar. Bu App proje repolarında merge edemez ve insan PR'ı açamaz. App açma: `python tools/create_apps.py serve`.

## Kurallar

1.  **Yalnızca insanlar karar verir.** Hiçbir agent rolünün bu repoya yazma izni yoktur; Claude'un App'i PR açabilir, merge insanındır. Buradaki her değişiklik bir 3a değişikliğidir.
2.  **Her değişiklik PR ile gelir** ve `technical` rolünün onayını ister.
3.  **Yeni kural observe modunda başlar**; enforce'a gözlenen bir sorun üzerine geçer.
4.  **Agent'ların ne yapacağı koddan değil veriden gelir.** Orchestrator iş akışı mantığı taşır; rol, izin ve prompt kararı taşımaz.

## Bilinen sınırlar (yerel profil)

*   Agent'lar yerel Docker container'ında çalışır (`limits.yaml`, `session.runner`; imaj `agent/`). Container yalnızca `egress_hosts` listesindeki adreslere çıkar ve operator makinesinden yalnızca workspace'i görür. Kimliği `secrets.env`'deki `CLAUDE_CODE_OAUTH_TOKEN` (`claude setup-token`) ya da `ANTHROPIC_API_KEY`'dir; `runner: local` eski, izolasyonsuz düzene döner.
*   Coder tek bir komut çalıştırabilir: `factory-test`, işin unit test'lerini workspace'in kopyasında koşar; bütün paket CI'dadır (`projects.yaml`, `agent_tests`).
*   Deploy adapter'ı ephemeral'dır: preview ve test environment'ı CI job'ının içinde yaşar.
*   Work item kayıtları SQLite'tadır; orchestrator GitHub'ı poll eder.
*   Tek repolu işler desteklenir. Exploratory check henüz yoktur. Güvenlik taramaları GitHub'ın public repodaki ücretsiz taramalarıdır (`setup_repo.py --security`) ve `gate-policy`'nin `secret-scan` kuralıdır; ikisi de observe'dur.
