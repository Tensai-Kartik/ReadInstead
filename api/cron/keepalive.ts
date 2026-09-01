import { createClient } from '@supabase/supabase-js';

export const config = {
  maxDuration: 15,
};

/**
 * Universal Vercel Serverless Function / Web Standard GET Handler
 * Used by Vercel Cron to ping Supabase and prevent 7-day inactivity pause.
 */
export async function GET(request: Request) {
  const startTime = Date.now();
  
  // 1. Verify Vercel Cron Secret (if configured)
  const authHeader = request.headers.get('authorization');
  const cronSecret = process.env.CRON_SECRET;

  if (cronSecret && authHeader !== `Bearer ${cronSecret}`) {
    return new Response(
      JSON.stringify({ error: 'Unauthorized: Invalid or missing CRON_SECRET authorization header' }),
      {
        status: 401,
        headers: { 'Content-Type': 'application/json' },
      }
    );
  }

  // 2. Resolve Supabase Environment Variables
  const supabaseUrl =
    process.env.SUPABASE_URL ||
    process.env.NEXT_PUBLIC_SUPABASE_URL ||
    process.env.VITE_SUPABASE_URL;

  const supabaseKey =
    process.env.SUPABASE_SERVICE_ROLE_KEY ||
    process.env.SUPABASE_ANON_KEY ||
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY ||
    process.env.VITE_SUPABASE_ANON_KEY;

  if (!supabaseUrl || !supabaseKey) {
    return new Response(
      JSON.stringify({
        error: 'Missing Supabase environment variables (SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY or SUPABASE_ANON_KEY).',
      }),
      {
        status: 500,
        headers: { 'Content-Type': 'application/json' },
      }
    );
  }

  try {
    const supabase = createClient(supabaseUrl, supabaseKey);

    // 3. Lightweight keepalive query on the videos table
    const { data, error } = await supabase.from('videos').select('id').limit(1);

    if (error) {
      // Fallback query to profiles if videos table doesn't exist
      const fallback = await supabase.from('profiles').select('id').limit(1);
      if (fallback.error) {
        throw new Error(error.message || fallback.error.message);
      }
    }

    const durationMs = Date.now() - startTime;

    return new Response(
      JSON.stringify({
        status: 'ok',
        message: 'Supabase keepalive ping successful',
        pingedAt: new Date().toISOString(),
        durationMs,
        rowsChecked: data?.length ?? 0,
      }),
      {
        status: 200,
        headers: {
          'Content-Type': 'application/json',
          'Cache-Control': 'no-store, max-age=0',
        },
      }
    );
  } catch (err: any) {
    return new Response(
      JSON.stringify({
        status: 'error',
        message: err?.message || 'Unknown database keepalive error',
        pingedAt: new Date().toISOString(),
      }),
      {
        status: 500,
        headers: { 'Content-Type': 'application/json' },
      }
    );
  }
}

/**
 * Standard Node.js Serverless Handler for Vercel functions (req, res)
 */
export default async function handler(req: any, res: any) {
  // If invoked with Node.js IncomingMessage / ServerResponse
  if (req && res && typeof res.status === 'function') {
    const startTime = Date.now();
    const authHeader = req.headers?.authorization;
    const cronSecret = process.env.CRON_SECRET;

    if (cronSecret && authHeader !== `Bearer ${cronSecret}`) {
      return res.status(401).json({
        error: 'Unauthorized: Invalid or missing CRON_SECRET authorization header',
      });
    }

    const supabaseUrl =
      process.env.SUPABASE_URL ||
      process.env.NEXT_PUBLIC_SUPABASE_URL ||
      process.env.VITE_SUPABASE_URL;

    const supabaseKey =
      process.env.SUPABASE_SERVICE_ROLE_KEY ||
      process.env.SUPABASE_ANON_KEY ||
      process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY ||
      process.env.VITE_SUPABASE_ANON_KEY;

    if (!supabaseUrl || !supabaseKey) {
      return res.status(500).json({
        error: 'Missing Supabase environment variables',
      });
    }

    try {
      const supabase = createClient(supabaseUrl, supabaseKey);
      const { data, error } = await supabase.from('videos').select('id').limit(1);

      if (error) {
        const fallback = await supabase.from('profiles').select('id').limit(1);
        if (fallback.error) throw new Error(error.message || fallback.error.message);
      }

      const durationMs = Date.now() - startTime;

      return res.status(200).json({
        status: 'ok',
        message: 'Supabase keepalive ping successful',
        pingedAt: new Date().toISOString(),
        durationMs,
        rowsChecked: data?.length ?? 0,
      });
    } catch (err: any) {
      return res.status(500).json({
        status: 'error',
        message: err?.message || 'Unknown database keepalive error',
        pingedAt: new Date().toISOString(),
      });
    }
  }

  // If invoked in Web Request format
  return GET(req);
}
