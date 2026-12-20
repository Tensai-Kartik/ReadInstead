import { createClient, type Session } from '@supabase/supabase-js';

const supabaseUrl = import.meta.env.VITE_SUPABASE_URL || 'https://placeholder.supabase.co';
const supabaseAnonKey = import.meta.env.VITE_SUPABASE_ANON_KEY || 'placeholder-key';

export const supabase = createClient(supabaseUrl, supabaseAnonKey);

export const isSupabaseConfigured = () => {
  return (
    !!import.meta.env.VITE_SUPABASE_URL &&
    import.meta.env.VITE_SUPABASE_URL !== 'https://placeholder.supabase.co' &&
    !!import.meta.env.VITE_SUPABASE_ANON_KEY &&
    import.meta.env.VITE_SUPABASE_ANON_KEY !== 'placeholder-key'
  );
};

export const MAX_SAFE_JWT_CHARS = 6000;
const AVATAR_STORAGE_PREFIX = 'readinstead_avatar_';

export function isOversizedAvatarUrl(url?: string | null): boolean {
  return typeof url === 'string' && (url.startsWith('data:') || url.length > 512);
}

export function getStoredAvatar(userId?: string): string {
  if (!userId) return '';
  try {
    return localStorage.getItem(`${AVATAR_STORAGE_PREFIX}${userId}`) || '';
  } catch {
    return '';
  }
}

export function setStoredAvatar(userId?: string, avatarUrl?: string | null): void {
  if (!userId) return;
  try {
    if (avatarUrl) {
      localStorage.setItem(`${AVATAR_STORAGE_PREFIX}${userId}`, avatarUrl);
    } else if (avatarUrl === '') {
      localStorage.removeItem(`${AVATAR_STORAGE_PREFIX}${userId}`);
    }
  } catch {
    // Ignore storage quota errors
  }
}

let activeJwtHealPromise: Promise<string | null> | null = null;
const attemptedHealUserIds = new Set<string>();

/**
 * Supabase Auth embeds all `user_metadata` directly inside `session.access_token`.
 * Storing a base64 `data:` image in `user_metadata.avatar_url` produces >16KB JWTs,
 * causing Vercel HTTP 494 (REQUEST_HEADER_TOO_LARGE) and Render ERR_CONNECTION_CLOSED.
 * Preserves the avatar in localStorage, clears it from Auth metadata, refreshes once,
 * and never returns a >6KB JWT.
 */
export async function healOversizedJwtIfNeeded(
  initialSession?: Session | null
): Promise<string | null> {
  if (!isSupabaseConfigured()) return null;

  let session = initialSession;
  if (!session) {
    try {
      const { data } = await supabase.auth.getSession();
      session = data.session;
    } catch {
      return null;
    }
  }
  if (!session?.access_token) return null;

  const userId = session.user?.id || '';
  const metaAvatar = session.user?.user_metadata?.avatar_url as string | undefined;
  const hasOversizedMeta = isOversizedAvatarUrl(metaAvatar);
  if (hasOversizedMeta && userId) {
    setStoredAvatar(userId, metaAvatar);
  }

  const isTokenTooLarge = session.access_token.length > MAX_SAFE_JWT_CHARS;
  if (!isTokenTooLarge && !hasOversizedMeta) {
    return session.access_token;
  }

  if (userId && attemptedHealUserIds.has(userId)) {
    return isTokenTooLarge ? null : session.access_token;
  }

  if (!activeJwtHealPromise) {
    if (userId) attemptedHealUserIds.add(userId);
    activeJwtHealPromise = (async () => {
      try {
        if (hasOversizedMeta) {
          const { error: updateErr } = await supabase.auth.updateUser({
            data: { avatar_url: null },
          });
          if (updateErr) {
            console.warn('Could not strip oversized avatar_url from auth metadata:', updateErr.message);
          }
        }
        const { data: refreshed, error: refreshErr } = await supabase.auth.refreshSession();
        const nextToken = refreshed?.session?.access_token;
        if (!refreshErr && nextToken && nextToken.length <= MAX_SAFE_JWT_CHARS) {
          return nextToken;
        }
        const { data: latest } = await supabase.auth.getSession();
        const fallbackToken = latest?.session?.access_token;
        if (fallbackToken && fallbackToken.length <= MAX_SAFE_JWT_CHARS) {
          return fallbackToken;
        }
        console.warn(
          `Supabase access token (${(fallbackToken || session?.access_token || '').length} chars) exceeds safe header limit; omitting Authorization header to prevent HTTP 494.`
        );
        return null;
      } catch (err) {
        console.warn('JWT heal failed:', err);
        return null;
      } finally {
        activeJwtHealPromise = null;
      }
    })();
  }

  return activeJwtHealPromise;
}
