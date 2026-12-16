#ifndef NIRNAY_EXECUTION_MIGRATIONS_HPP_
#define NIRNAY_EXECUTION_MIGRATIONS_HPP_

#include "execution.hpp"

#include <libpq-fe.h>

#include <string>

namespace nirnay {

void ConfigureExecutionSchema(PGconn* connection, ExecutionSchemaMode mode);

void MigrateExecutionSchema(
    const std::string& connection_string,
    const std::string& application_name = "nirnay-execution-migrations");

}

#endif
