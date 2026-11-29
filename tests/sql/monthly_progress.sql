-- Disposable database only. All fixture data rolls back.
BEGIN;
DO $$
DECLARE
    owner_a uuid := gen_random_uuid();
    owner_b uuid := gen_random_uuid();
    target_id uuid := gen_random_uuid();
    source_a uuid := gen_random_uuid();
    source_b uuid := gen_random_uuid();
    source_c uuid := gen_random_uuid();
    image_id uuid := gen_random_uuid();
    saved_id uuid;
    result jsonb := '{"overall":{"status":"DONE","similarity_score":62,"score_source":"RULE","summary":"fixture"},"parts":[],"excluded":[],"disclaimer":"fixture"}';
BEGIN
    INSERT INTO public.users(user_id) VALUES (owner_a), (owner_b);
    INSERT INTO public.analysis_session(session_id,user_id,status)
    VALUES (target_id,owner_a,'ACTIVE'), (source_a,owner_a,'ARCHIVED'),
           (source_b,owner_a,'ARCHIVED'), (source_c,owner_b,'ARCHIVED');
    INSERT INTO public.photo(photo_id,session_id,kind) VALUES (image_id,source_a,'USER');
    INSERT INTO public.monthly_progress(user_id,target_session_id,analysis_session_id,
        measured_at,reference_sha256,user_photo_id,analysis,is_demo)
    VALUES(owner_a,target_id,source_a,'2026-09-01',repeat('a',64),image_id,result,true)
    RETURNING record_id INTO saved_id;

    BEGIN
        INSERT INTO public.monthly_progress(user_id,target_session_id,analysis_session_id,
            measured_at,reference_sha256,analysis)
        VALUES(owner_a,target_id,source_b,'2026-09-25',repeat('a',64),result);
        RAISE EXCEPTION 'Duplicate month was allowed';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO public.monthly_progress(user_id,target_session_id,analysis_session_id,
            measured_at,reference_sha256,analysis)
        VALUES(owner_a,target_id,source_c,'2026-10-01',repeat('a',64),result);
        RAISE EXCEPTION 'Another account was linked';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO public.monthly_progress(user_id,target_session_id,analysis_session_id,
            measured_at,reference_sha256,analysis)
        VALUES(owner_a,target_id,source_b,'2026-10-01',repeat('a',64),'{}');
        RAISE EXCEPTION 'Unfinished analysis was accepted';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    -- Replacing/removing a source photo cannot delete the saved analysis snapshot.
    DELETE FROM public.photo WHERE photo_id=image_id;
    IF NOT EXISTS (SELECT 1 FROM public.monthly_progress WHERE record_id=saved_id
        AND user_photo_id IS NULL AND analysis #>> '{overall,similarity_score}'='62') THEN
        RAISE EXCEPTION 'Photo deletion removed saved score';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.analysis_session WHERE session_id=target_id AND status='ACTIVE') THEN
        RAISE EXCEPTION 'Active workout session changed';
    END IF;
    IF has_table_privilege('authenticated','public.monthly_progress','SELECT')
       OR has_table_privilege('service_role','public.monthly_progress','UPDATE') THEN
        RAISE EXCEPTION 'History access/overwrite permissions are too broad';
    END IF;
END;
$$;
ROLLBACK;
