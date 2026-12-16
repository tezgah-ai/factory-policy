# factory-policy

AI-native yazılım fabrikasının kuralları ve kendine ait kodu. Tasarım: [`tezgah-ai/factory-knowledge`](https://github.com/tezgah-ai/factory-knowledge), `docs/designs/ai-native-factory.md`.

## Bu repoda ne durur

*   `gate-policy` kontrolü ve kuralların modları (`kapalı / gözlem / zorunlu`)
*   Rol tanımları ve her rolün gönderebileceği talep türleri
*   Rol promptları
*   Bütçeler ve kendini iyileştirme kataloğu
*   Orkestratör servisinin kodu
*   Proje repolarında organizasyon seviyesinde zorunlu çalışan workflow'lar

Klasör yapısı ilgili F-spec'lerde belirlenir (F3 roller, F5 policy-as-code, orkestratör). Belirlenmeden buraya dosya eklenmez.

## Kurallar

1.  **Sadece insanlar yazar.** Hiçbir ajan GitHub App'inin bu repoya yazma izni yoktur. Buradaki her değişiklik bir 3a değişikliğidir (fabrika kurallarında değişiklik).
2.  **Her değişiklik PR ile gelir** ve `CODEOWNERS`'taki `technical` takımının onayını gerektirir.
3.  **İşler sabitlenir.** Her iş kaydı başladığı andaki bu reponun commit SHA'sıyla çalışır. Devam eden işler sonradan yapılan kural değişikliğinden etkilenmez.
4.  **Ajanların ne yapacağına dair kararlar koddan değil, buradaki yapılandırmadan gelir.** Orkestratör iş akışı mantığı içerir; rol, izin ve prompt kararı içermez.

## Durum

*   Branch protection ve `CODEOWNERS` zorunluluğu, organizasyon Team planına geçince açılır (private repoda Free planda yoktur). O zamana kadar 2. kural elle uygulanır.
