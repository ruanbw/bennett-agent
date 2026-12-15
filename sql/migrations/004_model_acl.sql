-- 004: provider_model 表补 min_role / supports_vision 两列与 min_role CHECK（模型 ACL 与视觉能力，559029b）。
-- 目标形状与 sql/init.sql 中 provider_model 建表的同名列/约束逐字一致（新库不重放本文件，存量库靠它补齐）。
-- min_role 默认 'user' = 全员可用，存量行行为不变；supports_vision 可空，NULL = 未知（不拦截）。
-- 全部语句幂等，重复执行是 no-op。
-- 注意：不要改本文件已发布的形状了，日后修正结构靠再加一份新迁移。

ALTER TABLE provider_model ADD COLUMN IF NOT EXISTS min_role VARCHAR(20) NOT NULL DEFAULT 'user';
ALTER TABLE provider_model ADD COLUMN IF NOT EXISTS supports_vision BOOLEAN;

DO $$
BEGIN
    ALTER TABLE provider_model ADD CONSTRAINT ck_provider_model_min_role
        CHECK (min_role IN ('user', 'admin', 'superadmin'));
EXCEPTION WHEN duplicate_object THEN NULL;
END
$$;
