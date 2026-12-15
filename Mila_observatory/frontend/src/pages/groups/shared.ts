export function formatTime(seconds: number | null) {
  return seconds === null ? 'Нет данных' : new Date(seconds * 1000).toLocaleString('ru-RU');
}

export function formatBytes(bytes: number) {
  if (bytes < 1024) return bytes + ' Б';
  return bytes < 1048576 ? (bytes / 1024).toFixed(1) + ' КиБ' : (bytes / 1048576).toFixed(2) + ' МиБ';
}

export function money(usd: number | null) {
  if (usd == null) return 'Цена неизвестна';
  if (usd > 0 && usd < 0.000001) return '< $0.000001';
  return '$' + Number(usd.toFixed(6)).toString();
}
