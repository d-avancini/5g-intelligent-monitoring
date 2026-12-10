cmake_minimum_required(VERSION 3.16)
project(oai_otel CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
find_package(opentelemetry-cpp CONFIG REQUIRED)
find_package(Threads REQUIRED)
find_package(CURL REQUIRED)
find_package(Protobuf REQUIRED)
find_package(nlohmann_json CONFIG REQUIRED)
add_library(oai_otel SHARED oai_otel.cpp)
target_include_directories(oai_otel PUBLIC ${OPENTELEMETRY_CPP_INCLUDE_DIRS})
# The OpenTelemetry static libraries are linked INTO liboai_otel.so; NFs only need this one library.
# --exclude-libs keeps the SDK/exporter symbols private so they cannot clash with anything in the NF.
target_link_libraries(oai_otel PRIVATE ${OPENTELEMETRY_CPP_LIBRARIES}
                      protobuf::libprotobuf CURL::libcurl Threads::Threads
                      -Wl,--exclude-libs,ALL)
install(TARGETS oai_otel LIBRARY DESTINATION lib)
install(FILES oai_otel_api.hpp oai_otel_nghttp2.hpp DESTINATION include)
