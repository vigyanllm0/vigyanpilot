-- 0130: Admin manual subscription grants need an explicit plan expiry column.
-- trial_ends_at / pro_expires_at only cover trial and academic Pro grants;
-- manual admin changes can set any tier (free/trial/pro/lab/enterprise) with a
-- single expiry timestamp used by payments/status, tool trials and daily limits.
ALTER TABLE users ADD COLUMN IF NOT EXISTS plan_expires_at DOUBLE PRECISION DEFAULT 0;
