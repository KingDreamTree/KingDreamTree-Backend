-- Additive history only: current photos, diagnoses, routines and ACTIVE sessions are unchanged.
CREATE UNIQUE INDEX analysis_session_owner_uniq
    ON public.analysis_session (session_id, user_id);

CREATE TABLE public.monthly_progress (
    record_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public.users(user_id) ON DELETE CASCADE,
    target_session_id uuid NOT NULL,
    analysis_session_id uuid NOT NULL UNIQUE,
    measured_at date NOT NULL,
    reference_sha256 text NOT NULL CHECK (reference_sha256 ~ '^[0-9a-f]{64}$'),
    reference_photo_id uuid REFERENCES public.photo(photo_id) ON DELETE SET NULL,
    user_photo_id uuid REFERENCES public.photo(photo_id) ON DELETE SET NULL,
    analysis jsonb NOT NULL CHECK (
        COALESCE(jsonb_typeof(analysis) = 'object'
        AND analysis #>> '{overall,status}' = 'DONE', false)
    ),
    is_demo boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (target_session_id, user_id)
        REFERENCES public.analysis_session(session_id, user_id) ON DELETE CASCADE,
    FOREIGN KEY (analysis_session_id, user_id)
        REFERENCES public.analysis_session(session_id, user_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX monthly_progress_month_uniq ON public.monthly_progress
    (user_id, target_session_id, (date_trunc('month', measured_at::timestamp)));
CREATE INDEX monthly_progress_owner_date_idx ON public.monthly_progress
    (user_id, measured_at DESC);

ALTER TABLE public.monthly_progress ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.monthly_progress FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON TABLE public.monthly_progress TO service_role;
COMMENT ON TABLE public.monthly_progress IS
    'Completed analysis snapshots grouped by one fixed target. One record per month; no overwrite.';
