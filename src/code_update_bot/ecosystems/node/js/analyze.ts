// Code Update Bot - Node analizcisi (Hafta 3'te doldurulacak)
//
// Python tarafı bu programı alt süreç olarak çalıştırır:
//   node dist/analyze.js api-diff --package express --old 4.21.0 --new 5.0.0
//   node dist/analyze.js impact --project ./proje --changes changes.json
//
// Sonuç her zaman stdout'a JSON olarak yazılır; alanlar models.py ile aynıdır.

const [command] = process.argv.slice(2);

console.log(JSON.stringify({ error: `henüz hazır değil: ${command ?? "komut yok"}` }));
process.exit(2);
