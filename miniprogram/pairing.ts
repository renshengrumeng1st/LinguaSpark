function normalizedService(value: string): string {
  const match = /^(https?):\/\/([a-z0-9.:[\]-]+)((?:\/[a-z0-9_-]+)*)$/i.exec(value.replace(/\/+$/, ""));
  if (!match) return "";
  const scheme = match[1].toLowerCase();
  const authority = match[2].toLowerCase().replace(scheme === "https" ? /:443$/ : /:80$/, "");
  if (scheme === "http" && !/^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/.test(authority)) return "";
  return scheme + "://" + authority + match[3];
}

export function scannedPairCode(result: string, serviceOrigin: string): string {
  const match = /^(.*)\/#pair=([0-9a-f]{12})$/i.exec(result.trim());
  if (!match) return "";
  const expected = normalizedService(serviceOrigin);
  if (!expected || normalizedService(match[1]) !== expected) return "";
  return match[2].toLowerCase();
}
