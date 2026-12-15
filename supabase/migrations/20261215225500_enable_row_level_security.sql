-- One signed-in user can read and write only their own financial and health rows.
-- The id is the Google subject stored on users.id, taken only from the
-- signed JWT `sub` claim. Unsigned request headers are ignored.
-- User requests use role `authenticated`, so row-level security applies.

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

-- Tables that store user_id directly.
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

-- Saved simulator reports are created outside the original migrations.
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
  END IF;
END $$;

-- The cycle-completion function runs as its owner, so policies do not apply
-- inside it. Refuse a call whose user id is not the signed-in visitor.
CREATE OR REPLACE FUNCTION complete_and_start_next_plan(
    p_user_id TEXT,
    p_old_plan_id UUID,
    p_current_weight_kg DECIMAL,
    p_new_target_weight_kg DECIMAL,
    p_new_target_date DATE
) RETURNS UUID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    new_id UUID;
    old_rate DECIMAL;
    old_kcal INT;
    old_sex CHAR(1);
    old_exercise_target INT;
    old_was_vlcd BOOLEAN;
    new_kcal INT;
BEGIN
    IF p_user_id IS DISTINCT FROM public.app_current_user_id() THEN
        RAISE EXCEPTION 'No active plan found for user';
    END IF;

    UPDATE weight_plans
    SET status = 'completed', updated_at = NOW()
    WHERE id = p_old_plan_id
      AND user_id = p_user_id
      AND status = 'active'
    RETURNING weekly_rate_kg,
              daily_kcal_target,
              sex,
              weekly_exercise_min_target,
              (daily_kcal_target < 800)
    INTO old_rate, old_kcal, old_sex, old_exercise_target, old_was_vlcd;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'No active plan found for user';
    END IF;

    new_kcal := CASE
        WHEN old_was_vlcd AND old_sex = 'M' THEN 1900
        WHEN old_was_vlcd AND old_sex = 'F' THEN 1400
        WHEN old_was_vlcd                   THEN 1500
        ELSE old_kcal
    END;

    INSERT INTO weight_plans (
        user_id, start_weight_kg, target_weight_kg, weekly_rate_kg,
        daily_kcal_target, weekly_exercise_min_target,
        start_date, target_date, sex, previous_plan_id, status
    )
    VALUES (
        p_user_id, p_current_weight_kg, p_new_target_weight_kg, old_rate,
        new_kcal, old_exercise_target,
        (NOW() AT TIME ZONE 'Europe/London')::DATE, p_new_target_date, old_sex, p_old_plan_id, 'active'
    )
    RETURNING id INTO new_id;

    RETURN new_id;
END;
$$;

REVOKE ALL ON FUNCTION public.complete_and_start_next_plan(text, uuid, numeric, numeric, date) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.complete_and_start_next_plan(text, uuid, numeric, numeric, date) TO authenticated;

REVOKE ALL ON TABLE
  public.users,
  public.categories,
  public.accounts,
  public.account_values,
  public.weight_plans,
  public.weight_entries,
  public.food_entries,
  public.exercise_entries,
  public.earned_badges
FROM anon;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE
  public.users,
  public.categories,
  public.accounts,
  public.account_values,
  public.weight_plans,
  public.weight_entries,
  public.food_entries,
  public.exercise_entries,
  public.earned_badges
TO authenticated;
