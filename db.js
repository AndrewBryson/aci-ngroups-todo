import sql from 'mssql';

export function sqlConfig() {
  return {
    server: process.env.SQL_SERVER,
    database: process.env.SQL_DATABASE,
    authentication: {
      type: 'azure-active-directory-default',
      options: { clientId: process.env.AZURE_CLIENT_ID }
    },
    options: { encrypt: true, trustServerCertificate: false },
    pool: { max: 5, min: 0, idleTimeoutMillis: 30000 },
    connectionTimeout: 15000,
    requestTimeout: 15000
  };
}

export async function connectStore() {
  const pool = await new sql.ConnectionPool(sqlConfig()).connect();
  pool.on('error', error => console.error('SQL pool error:', error.message));
  const request = id => pool.request().input('id', sql.UniqueIdentifier, id);
  const withTodo = (req, todo) => req
    .input('title', sql.NVarChar(200), todo.title)
    .input('completed', sql.Bit, todo.completed);
  return {
    health: async () => { await pool.request().query('SELECT 1 AS healthy'); },
    list: async () => (await pool.request().query(
      'SELECT TOP (100) id, title, completed, createdAt FROM dbo.Todos ORDER BY createdAt DESC, id'
    )).recordset,
    get: async id => (await request(id).query(
      'SELECT id, title, completed, createdAt FROM dbo.Todos WHERE id = @id'
    )).recordset[0],
    create: async todo => (await withTodo(pool.request(), todo).query(
      'INSERT dbo.Todos (title, completed) OUTPUT inserted.* VALUES (@title, @completed)'
    )).recordset[0],
    update: async (id, todo) => (await withTodo(request(id), todo).query(
      'UPDATE dbo.Todos SET title = @title, completed = @completed OUTPUT inserted.* WHERE id = @id'
    )).recordset[0],
    remove: async id => (await request(id).query(
      'DELETE FROM dbo.Todos WHERE id = @id'
    )).rowsAffected[0] === 1,
    close: () => pool.close()
  };
}
