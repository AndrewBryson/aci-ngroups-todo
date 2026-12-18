import sql from 'mssql';
import { sqlConfig } from './db.js';

const pool = await new sql.ConnectionPool(sqlConfig()).connect();
try {
  await pool.request().query(`
    IF OBJECT_ID(N'dbo.Todos', N'U') IS NULL
      CREATE TABLE dbo.Todos (
        id uniqueidentifier NOT NULL CONSTRAINT PK_Todos PRIMARY KEY DEFAULT NEWID(),
        title nvarchar(200) NOT NULL,
        completed bit NOT NULL DEFAULT 0,
        createdAt datetime2 NOT NULL DEFAULT SYSUTCDATETIME()
      );
  `);
  const clientId = process.env.APP_CLIENT_ID;
  if (!/^[0-9a-f-]{36}$/i.test(clientId || '')) throw new Error('Invalid APP_CLIENT_ID');
  // WITH SID uses the client ID for applications/managed identities, not the object ID.
  await pool.request().input('clientId', sql.UniqueIdentifier, clientId).query(`
    IF EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'id-ngtodo'
      AND sid <> CONVERT(binary(16), @clientId))
      DROP USER [id-ngtodo];
    IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'id-ngtodo')
    BEGIN
      DECLARE @sid varchar(34) = CONVERT(varchar(34), CONVERT(binary(16), @clientId), 1);
      DECLARE @statement nvarchar(max) =
        N'CREATE USER [id-ngtodo] WITH SID = ' + @sid + N', TYPE = E';
      EXEC sp_executesql @statement;
    END;
    GRANT SELECT, INSERT, UPDATE, DELETE ON OBJECT::dbo.Todos TO [id-ngtodo];
  `);
  console.log('Database initialized; restricted CRUD user ready');
} finally {
  await pool.close();
}
