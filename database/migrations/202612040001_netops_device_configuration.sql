-- Dedicated permission for interactive device management. Viewers remain read-only.
BEGIN;

INSERT INTO permissions(permission_key, description, resource, action) VALUES
    ('devices.configure', 'Log in to and configure managed network devices.', 'devices', 'configure')
ON CONFLICT (permission_key) DO NOTHING;

INSERT INTO role_permissions(role_id, permission_id)
SELECT r.id, p.id
FROM roles r
CROSS JOIN permissions p
WHERE r.name IN ('super_admin', 'admin', 'company_admin', 'network_operator')
  AND p.permission_key = 'devices.configure'
ON CONFLICT (role_id, permission_id) DO NOTHING;

INSERT INTO schema_migrations(version)
VALUES ('202612040001_netops_device_configuration')
ON CONFLICT (version) DO NOTHING;

COMMIT;
