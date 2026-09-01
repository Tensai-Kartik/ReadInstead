import { createClient } from '@supabase/supabase-js';
import { NextResponse } from 'next/server';

export const dynamic = 'force-dynamic';

export async function GET(request: Request) {
  const startTime = Date.now();

  // 1. Verify Vercel Cron secret to prevent unauthorized public hits
  const authHeader = request.headers.get('authorization');
  const cronSecret = process.env.CRON_SECRET;

  if (cronSecret && authHeader !== `Bearer ${cronSecret}`) {
    return new NextResponse('Unauthorized: Invalid or missing CRON_SECRET', { status: 401 });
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
    return NextResponse.json(
      { error: 'Missing Supabase environment variables' },
      { status: 500 }
    );
  }

  try {
    const supabase = createClient(supabaseUrl, supabaseKey);

    // 3. Perform a lightweight ping query
    const { data, error } = await supabase.from('videos').select('id').limit(1);

    if (error) {
      const fallback = await supabase.from('profiles').select('id').limit(1);
      if (fallback.error) throw new Error(error.message || fallback.error.message);
    }

    const durationMs = Date.now() - startTime;

    return NextResponse.json({
      status: 'ok',
      message: 'Supabase keepalive ping successful',
      pingedAt: new Date().toISOString(),
      durationMs,
      rowsChecked: data?.length ?? 0,
    });
  } catch (err: any) {
    return NextResponse.json(
      {
        status: 'error',
        message: err?.message || 'Supabase query failed',
        pingedAt: new Date().toISOString(),
      },
      { status: 500 }
    );
  }
}
