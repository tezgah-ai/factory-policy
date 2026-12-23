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
| `.github/actions/` | Proje repolarının çağırdığı action'lar: `ci`, `gate-policy`, `deploy` |
| `tools/` | Kurulum yardımcıları: `setup_repo.py` (label, ruleset, güvenlik taramaları), `pin_policy.py` (projedeki action'ları bir SHA'ya pin'ler) |
| `drills/` | Elle koşulan drill'ler |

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

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e .[dev]     # Linux/macOS: .venv/bin/python
python -m pytest tests -q                 # kontrollerin unit test'leri
python -m orchestrator doctor             # kurulum kontrolü
python -m orchestrator run                # poll döngüsü; Ctrl+C ile durur
python -m orchestrator status [WI-...]    # işler ya da bir işin audit log'u
python -m orchestrator kill-switch on     # bütün session'ları ve merge'leri durdurur
```

Kayıtlar `FACTORY_HOME` klasöründe durur (varsayılan `~/.factory`): `factory.db` (work item'lar), `audit.jsonl` (audit log), `sessions/` (her session'ın workspace'i ve çıktısı).

Agent'lar varsayılan olarak bu makinede oturum açılmış `claude` hesabıyla çalışır. Console API anahtarıyla çalıştırmak için `FACTORY_HOME/secrets.env` dosyasına `ANTHROPIC_API_KEY=...` satırı yazılır (dosya repoda durmaz); `doctor` hangisinin kullanıldığını gösterir.

Bir iş başlatmak için proje reposunda **Intent** issue'su açılır. Spec PR'ını onaylamak için PR'da *Review changes → Comment* ile `/approve`, düzeltme istemek için `/revise <istek>` yazılır.

## Kimlik modu

`defaults/identity.yaml`, `mode`:

*   `bootstrap` (şimdiki): GitHub App'ler kurulana kadar. Bütün yazmalar operator hesabının token'ıyla yapılır; rol, commit'in `Factory-Role` trailer'ından okunur. Kimlik **doğrulanmaz**: görev ayrımı gateway'in ön kontrolüne ve workspace görünürlüğüne dayanır. `identity-verified` kuralı bunu her PR'da raporlar.
*   `apps` (hedef): her rol kendi GitHub App'iyle yazar ve `gate-policy` push eden App'e bakar.

## Kurallar

1.  **Yalnızca insanlar yazar.** Hiçbir agent'ın bu repoya yazma izni yoktur. Buradaki her değişiklik bir 3a değişikliğidir.
2.  **Her değişiklik PR ile gelir** ve `technical` rolünün onayını ister.
3.  **Yeni kural observe modunda başlar**; enforce'a gözlenen bir sorun üzerine geçer.
4.  **Agent'ların ne yapacağı koddan değil veriden gelir.** Orchestrator iş akışı mantığı taşır; rol, izin ve prompt kararı taşımaz.

## Bilinen sınırlar (yerel profil)

*   Container ve egress izolasyonu yoktur; agent'ın araçları workspace klasörüyle sınırlanır ve agent komut çalıştıramaz (`limits.yaml`, `session.allow_bash`).
*   Deploy adapter'ı ephemeral'dır: preview ve test environment'ı CI job'ının içinde yaşar.
*   Work item kayıtları SQLite'tadır; orchestrator GitHub'ı poll eder.
*   Tek repolu işler desteklenir. Holdout ve exploratory check henüz yoktur. Güvenlik taramaları GitHub'ın public repodaki ücretsiz taramalarıdır (`setup_repo.py --security`) ve `gate-policy`'nin `secret-scan` kuralıdır; ikisi de observe'dur.
