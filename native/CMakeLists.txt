cmake_minimum_required(VERSION 3.21)
project(lector_native LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_AUTOMOC ON)
set(CMAKE_AUTORCC ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

# Qt Multimedia is imported by Main.qml, so only its QML module is needed at
# run time; the controller never links it.
find_package(Qt6 6.5 REQUIRED COMPONENTS Core Concurrent Gui Network Qml Quick QuickControls2 Test Multimedia)

# The default server command is the Lector project beside native/.
get_filename_component(LECTOR_ROOT "${CMAKE_CURRENT_SOURCE_DIR}/.." ABSOLUTE)

# Everything but main.cpp and standalone pdf_worker.cpp, shared by the app and the tests.
file(GLOB lector_native_sources CONFIGURE_DEPENDS src/*.cpp src/*.h)
list(REMOVE_ITEM lector_native_sources
  ${CMAKE_CURRENT_SOURCE_DIR}/src/main.cpp
  ${CMAKE_CURRENT_SOURCE_DIR}/src/pdf_worker.cpp)
add_library(lector_native_core STATIC ${lector_native_sources})
target_include_directories(lector_native_core PUBLIC src)
target_link_libraries(lector_native_core PUBLIC
  Qt6::Core Qt6::Concurrent Qt6::DBus Qt6::Gui Qt6::Network Qt6::Qml Qt6::Quick Qt6::QuickControls2 Qt6::Multimedia)
target_compile_definitions(lector_native_core PUBLIC LECTOR_ROOT="${LECTOR_ROOT}")
target_compile_options(lector_native_core PUBLIC -Wall -Wextra)

add_executable(lector_native src/main.cpp src/resources.qrc)
target_link_libraries(lector_native PRIVATE lector_native_core)

# Optional persistent C++ PDF render worker (MuPDF + Poppler fallback, or Poppler; + libpng).
find_package(PkgConfig QUIET)
if(PkgConfig_FOUND)
  pkg_check_modules(POPPLER_CPP QUIET poppler-cpp)
  pkg_check_modules(PNG_LIB QUIET libpng)
  if(POPPLER_CPP_FOUND AND PNG_LIB_FOUND)
    add_executable(lumbre_pdf_worker src/pdf_worker.cpp)
    target_include_directories(lumbre_pdf_worker PRIVATE ${POPPLER_CPP_INCLUDE_DIRS} ${PNG_LIB_INCLUDE_DIRS})
    target_link_libraries(lumbre_pdf_worker PRIVATE ${POPPLER_CPP_LIBRARIES} ${PNG_LIB_LIBRARIES})
    target_compile_options(lumbre_pdf_worker PRIVATE -Wall -Wextra -O2)

    pkg_check_modules(MUPDF QUIET IMPORTED_TARGET mupdf)
    if(MUPDF_FOUND)
      target_compile_definitions(lumbre_pdf_worker PRIVATE LUMBRE_HAVE_MUPDF=1)
      target_link_libraries(lumbre_pdf_worker PRIVATE PkgConfig::MUPDF)
      message(STATUS "lumbre_pdf_worker backend: MuPDF (+ Poppler fallback)")
    else()
      find_path(MUPDF_INCLUDE_DIR mupdf/fitz.h)
      find_library(MUPDF_LIBRARY mupdf)
      if(MUPDF_INCLUDE_DIR AND MUPDF_LIBRARY)
        target_compile_definitions(lumbre_pdf_worker PRIVATE LUMBRE_HAVE_MUPDF=1)
        target_include_directories(lumbre_pdf_worker PRIVATE ${MUPDF_INCLUDE_DIR})
        target_link_libraries(lumbre_pdf_worker PRIVATE ${MUPDF_LIBRARY})
        message(STATUS "lumbre_pdf_worker backend: MuPDF (+ Poppler fallback)")
      else()
        message(STATUS "lumbre_pdf_worker backend: Poppler")
      endif()
    endif()
  endif()
endif()

# The tests load the real Main.qml, so they carry the resources too.
enable_testing()
add_executable(lector_native_tests tests/native_tests.cpp src/resources.qrc)
target_link_libraries(lector_native_tests PRIVATE lector_native_core Qt6::Test)
add_test(NAME lector_native_tests COMMAND lector_native_tests)
set_tests_properties(lector_native_tests PROPERTIES ENVIRONMENT QT_QPA_PLATFORM=offscreen)

include(GNUInstallDirs)
install(TARGETS lector_native RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})
if(TARGET lumbre_pdf_worker)
  install(TARGETS lumbre_pdf_worker RUNTIME DESTINATION ${CMAKE_INSTALL_BINDIR})
endif()
set(LUMBRE_BIN_PATH "${CMAKE_INSTALL_FULL_BINDIR}/lector_native")
configure_file(${CMAKE_CURRENT_SOURCE_DIR}/lumbre.desktop.in
               ${CMAKE_CURRENT_BINARY_DIR}/lumbre.desktop @ONLY)
install(FILES ${CMAKE_CURRENT_BINARY_DIR}/lumbre.desktop
        DESTINATION ${CMAKE_INSTALL_DATAROOTDIR}/applications)
install(FILES ${CMAKE_CURRENT_SOURCE_DIR}/src/icons/lumbre.svg
        DESTINATION ${CMAKE_INSTALL_DATAROOTDIR}/icons/hicolor/scalable/apps)
