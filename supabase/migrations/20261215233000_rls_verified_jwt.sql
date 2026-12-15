-- Replace any earlier policy that trusted an unsigned request header.
-- Identity is only the signed JWT `sub`. The anon role cannot read or write
-- these tables. User requests use role `authenticated`.

CREATE OR REPLACE FUNCTION public.app_current_user_id()
RETURNS text
LANGUAGE plpgsql
STABLE
SET search_path = ''
AS $$
DECLARE
  subject text;
BEGIN
  BEGIN
    subject := nullif(auth.jwt() ->> 'sub', '');
  EXCEPTION WHEN OTHERS THEN
    subject := NULL;
  END;
  RETURN subject;
END;
$$;

REVOKE ALL ON FUNCTION public.app_current_user_id() FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.app_current_user_id() TO authenticated;

DO $$
DECLARE
  tbl text;
BEGIN
  FOREACH tbl IN ARRAY ARRAY[
    'categories',
    'accounts',
    'weight_plans',
    'weight_entries',
    'food_entries',
    'exercise_entries',
    'earned_badges'
  ]
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', tbl);
    EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', tbl);
    EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', tbl || '_owner', tbl);
    EXECUTE format(
      'CREATE POLICY %I ON public.%I FOR ALL TO authenticated '
      'USING (user_id = (SELECT public.app_current_user_id())) '
      'WITH CHECK (user_id = (SELECT public.app_current_user_id()))',
      tbl || '_owner',
      tbl
    );
    EXECUTE format('REVOKE ALL ON TABLE public.%I FROM anon', tbl);
    EXECUTE format(
      'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO authenticated',
      tbl
    );
  END LOOP;
END $$;

ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.users FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS users_owner ON public.users;
CREATE POLICY users_owner ON public.users
  FOR ALL
  TO authenticated
  USING (id = (SELECT public.app_current_user_id()))
  WITH CHECK (id = (SELECT public.app_current_user_id()));
REVOKE ALL ON TABLE public.users FROM anon;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.users TO authenticated;

ALTER TABLE public.account_values ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.account_values FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS account_values_owner ON public.account_values;
CREATE POLICY account_values_owner ON public.account_values
  FOR ALL
  TO authenticated
  USING (
    EXISTS (
      SELECT 1
      FROM public.accounts
      WHERE accounts.id = account_values.account_id
        AND accounts.user_id = (SELECT public.app_current_user_id())
    )
  )
  WITH CHECK (
    EXISTS (
      SELECT 1
      FROM public.accounts
      WHERE accounts.id = account_values.account_id
        AND accounts.user_id = (SELECT public.app_current_user_id())
    )
  );
REVOKE ALL ON TABLE public.account_values FROM anon;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.account_values TO authenticated;

DO $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = 'public'
      AND table_name = 'simulation_reports'
      AND column_name = 'user_id'
  ) THEN
    EXECUTE 'ALTER TABLE public.simulation_reports ENABLE ROW LEVEL SECURITY';
    EXECUTE 'ALTER TABLE public.simulation_reports FORCE ROW LEVEL SECURITY';
    EXECUTE 'DROP POLICY IF EXISTS simulation_reports_owner ON public.simulation_reports';
    EXECUTE $policy$
      CREATE POLICY simulation_reports_owner ON public.simulation_reports
        FOR ALL
        TO authenticated
        USING (user_id = (SELECT public.app_current_user_id()))
        WITH CHECK (user_id = (SELECT public.app_current_user_id()))
    $policy$;
    EXECUTE 'REVOKE ALL ON TABLE public.simulation_reports FROM anon';
    EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.simulation_reports TO authenticated';
  END IF;
END $$;

REVOKE ALL ON FUNCTION public.complete_and_start_next_plan(text, uuid, numeric, numeric, date) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.complete_and_start_next_plan(text, uuid, numeric, numeric, date) TO authenticated;
